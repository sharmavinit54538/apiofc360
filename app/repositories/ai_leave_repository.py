"""AI Leave Repository executing real, tenant-isolated PostgreSQL queries for Leave Assistant."""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import and_, case, extract, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.exceptions import BadRequestException

from app.models.calendar.holiday import HolidayCalendar
from app.models.core_modules import AIInteraction, Holiday
from app.models.department import Department
from app.models.employee import Employee
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.leave import CompOffLedger, LeaveRequest
from app.models.leave_balance import LeaveBalance
from app.models.onboarding import CompanySettings, LeavePolicy
from app.models.settings_models import LeaveSettings
from app.models.shift import EmployeeShiftAssignment, Shift
from app.services.leave_service import normalize_leave_type

logger = logging.getLogger(__name__)

_WEEKDAY_FULL = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]
_DAY_ALIAS = {
    "mon": "Monday",
    "monday": "Monday",
    "tue": "Tuesday",
    "tues": "Tuesday",
    "tuesday": "Tuesday",
    "wed": "Wednesday",
    "wednesday": "Wednesday",
    "thu": "Thursday",
    "thur": "Thursday",
    "thurs": "Thursday",
    "thursday": "Thursday",
    "fri": "Friday",
    "friday": "Friday",
    "sat": "Saturday",
    "saturday": "Saturday",
    "sun": "Sunday",
    "sunday": "Sunday",
}


def _to_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, bool):
        return float(int(val))
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _safe_round(val: Any, ndigits: int = 1) -> Optional[float]:
    f = _to_float(val)
    if f is None:
        return None
    return round(f, ndigits)


def _normalize_working_days(raw: Any) -> List[str]:
    if raw is None:
        return []
    days_list: Iterable[Any] = []
    if isinstance(raw, list):
        days_list = raw
    elif isinstance(raw, dict):
        if isinstance(raw.get("days"), list):
            days_list = raw["days"]
        elif isinstance(raw.get("working_days"), list):
            days_list = raw["working_days"]
    out: List[str] = []
    seen = set()
    for item in days_list:
        key = str(item or "").strip().lower()
        canonical = _DAY_ALIAS.get(key)
        if canonical and canonical not in seen:
            out.append(canonical)
            seen.add(canonical)
    return out


def _dates_overlap(s1: date, e1: date, s2: date, e2: date) -> bool:
    return s1 <= e2 and e1 >= s2


class AILeaveRepository:
    """Repository executing real tenant- and scope-isolated PostgreSQL queries."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @staticmethod
    def _require_company_id(company_id: Optional[uuid.UUID]) -> uuid.UUID:
        if company_id is None:
            raise ValueError("company_id is required for Leave Assistant repository queries.")
        return company_id

    @staticmethod
    def _empty_scope(allowed_employee_ids: Optional[Sequence[uuid.UUID]]) -> bool:
        return allowed_employee_ids is not None and len(allowed_employee_ids) == 0

    @staticmethod
    def _emp_filters(
        cid: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
    ) -> List[Any]:
        filters: List[Any] = [
            Employee.company_id == cid,
            Employee.is_deleted == False,  # noqa: E712
            Employee.status.ilike("ACTIVE"),
        ]
        if allowed_employee_ids is not None:
            filters.append(Employee.id.in_(list(allowed_employee_ids)))
        if department_id is not None:
            filters.append(Employee.department_id == department_id)
        return filters

    async def get_employee_non_pii(
        self,
        company_id: uuid.UUID,
        employee_id: uuid.UUID,
    ) -> Optional[Dict[str, Any]]:
        """Load strictly non-PII employee attributes without decrypting PII columns."""
        row = (
            await self.session.execute(
                select(
                    Employee.id,
                    Employee.company_id,
                    Employee.user_id,
                    Employee.employee_id,
                    Employee.first_name,
                    Employee.last_name,
                    Employee.department,
                    Employee.department_id,
                    Employee.designation,
                    Employee.reporting_manager_id,
                    Employee.manager_id,
                    Employee.joining_date,
                    Employee.probation_period_months,
                    Employee.employment_status,
                    Employee.branch,
                    Employee.shift,
                ).where(
                    and_(
                        Employee.id == employee_id,
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,  # noqa: E712
                    )
                )
            )
        ).first()
        if not row:
            return None
        return {
            "id": row.id,
            "company_id": row.company_id,
            "user_id": row.user_id,
            "employee_code": row.employee_id,
            "full_name": f"{row.first_name or ''} {row.last_name or ''}".strip() or "Employee",
            "department": str(row.department or "General"),
            "department_id": row.department_id,
            "designation": row.designation or "",
            "manager_emp_id": row.reporting_manager_id or row.manager_id,
            "joining_date": row.joining_date,
            "probation_period_months": row.probation_period_months,
            "employment_status": str(row.employment_status or "ACTIVE").upper(),
            "branch": row.branch,
            "shift": row.shift,
        }

    async def get_total_active_employees(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
    ) -> int:
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return 0
        stmt = select(func.count(Employee.id)).where(
            and_(
                *self._emp_filters(
                    cid,
                    allowed_employee_ids=allowed_employee_ids,
                    department_id=department_id,
                )
            )
        )
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def get_company_holidays(
        self,
        company_id: uuid.UUID,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Fetch real company holidays from HolidayCalendar and Holiday strictly scoped by company_id."""
        cid = self._require_company_id(company_id)
        hc_filters: List[Any] = [
            HolidayCalendar.company_id == cid,
            HolidayCalendar.is_archived == False,  # noqa: E712
            HolidayCalendar.is_optional == False,  # noqa: E712
        ]
        h_filters: List[Any] = [Holiday.company_id == cid]
        if start_date is not None:
            hc_filters.append(HolidayCalendar.holiday_date >= start_date)
            h_filters.append(Holiday.holiday_date >= start_date)
        if end_date is not None:
            hc_filters.append(HolidayCalendar.holiday_date <= end_date)
            h_filters.append(Holiday.holiday_date <= end_date)

        hc_rows = (
            await self.session.execute(
                select(
                    HolidayCalendar.id,
                    HolidayCalendar.holiday_name,
                    HolidayCalendar.holiday_date,
                    HolidayCalendar.holiday_type,
                )
                .where(and_(*hc_filters))
                .order_by(HolidayCalendar.holiday_date.asc())
                .limit(limit)
            )
        ).fetchall()

        h_rows = (
            await self.session.execute(
                select(
                    Holiday.id,
                    Holiday.name,
                    Holiday.holiday_date,
                    Holiday.type,
                )
                .where(and_(*h_filters))
                .order_by(Holiday.holiday_date.asc())
                .limit(limit)
            )
        ).fetchall()

        dedup: Dict[Tuple[date, str], Dict[str, Any]] = {}
        for hid, name, hdate, htype in hc_rows:
            clean_name = str(name or "").strip()
            if clean_name and hdate:
                dedup[(hdate, clean_name.lower())] = {
                    "id": str(hid),
                    "name": clean_name,
                    "holiday_date": hdate.isoformat(),
                    "_date": hdate,
                    "day_of_week": hdate.strftime("%A"),
                    "holiday_type": str(htype or "COMPANY").upper(),
                }
        for hid, name, hdate, htype in h_rows:
            clean_name = str(name or "").strip()
            key = (hdate, clean_name.lower()) if clean_name and hdate else None
            if key and key not in dedup:
                dedup[key] = {
                    "id": str(hid),
                    "name": clean_name,
                    "holiday_date": hdate.isoformat(),
                    "_date": hdate,
                    "day_of_week": hdate.strftime("%A"),
                    "holiday_type": str(htype or "COMPANY").upper(),
                }

        ordered = sorted(dedup.values(), key=lambda x: x["_date"])
        return ordered[:limit]

    async def get_company_leave_rules(self, company_id: uuid.UUID) -> Dict[str, Any]:
        """Load real LeavePolicy rows, LeaveSettings, and CompanySettings working_days."""
        cid = self._require_company_id(company_id)

        pol_rows = (
            await self.session.execute(
                select(LeavePolicy)
                .where(
                    and_(
                        LeavePolicy.company_id == cid,
                        func.upper(func.coalesce(LeavePolicy.status, "ACTIVE")) == "ACTIVE",
                    )
                )
                .order_by(LeavePolicy.name.asc())
            )
        ).scalars().all()

        settings_row = (
            await self.session.execute(
                select(LeaveSettings).where(LeaveSettings.company_id == cid).limit(1)
            )
        ).scalar_one_or_none()

        comp_settings = (
            await self.session.execute(
                select(CompanySettings).where(CompanySettings.company_id == cid).limit(1)
            )
        ).scalar_one_or_none()

        working_days = _normalize_working_days(comp_settings.working_days if comp_settings else None)
        weekly_offs = [d for d in _WEEKDAY_FULL if d not in working_days] if working_days else []

        policies = [
            {
                "id": str(p.id),
                "name": p.name,
                "leave_type": normalize_leave_type(p.leave_type or p.name),
                "days_allowed": float(p.days_allowed or 0),
                "min_advance_notice_days": int(p.min_advance_notice_days or 0),
                "max_team_absent_pct": float(p.max_team_absent_pct if p.max_team_absent_pct is not None else 100.0),
                "check_holiday_roster_clash": bool(p.check_holiday_roster_clash),
                "sandwich_rule_enabled": bool(p.sandwich_rule_enabled),
                "auto_approve_enabled": bool(p.auto_approve_enabled),
                "max_auto_approve_days": float(p.max_auto_approve_days or 0),
                "description": p.description,
            }
            for p in pol_rows
        ]

        settings_dict = {
            "leave_year_start_month": int(settings_row.leave_year_start_month) if settings_row else 1,
            "allow_half_day_leave": bool(settings_row.allow_half_day_leave) if settings_row else True,
            "allow_negative_balance": bool(settings_row.allow_negative_balance) if settings_row else False,
            "require_manager_approval": bool(settings_row.require_manager_approval) if settings_row else True,
            "max_consecutive_leave_days": int(settings_row.max_consecutive_leave_days) if settings_row else 30,
            "carry_forward_enabled": bool(settings_row.carry_forward_enabled) if settings_row else True,
            "carry_forward_limit": int(settings_row.carry_forward_limit) if settings_row else 10,
            "leave_encashment_enabled": bool(settings_row.leave_encashment_enabled) if settings_row else False,
            "working_days": working_days,
            "weekly_offs": weekly_offs,
            "configured": settings_row is not None or comp_settings is not None,
        }

        return {"policies": policies, "settings": settings_dict}

    async def get_employee_balances_read_only(
        self,
        company_id: uuid.UUID,
        employee_id: uuid.UUID,
        *,
        target_date: Optional[date] = None,
        company_policies: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[List[Dict[str, Any]], float]:
        """Compute employee's real leave balances across EmployeeLeavePolicy, LeaveBalance, LeavePolicy, PENDING leaves, and CompOff."""
        cid = self._require_company_id(company_id)
        ref_date = target_date or date.today()
        ref_year = ref_date.year
        employee_exists = await self.session.scalar(
            select(Employee.id).where(
                Employee.id == employee_id,
                Employee.company_id == cid,
                Employee.is_deleted.is_(False),
            )
        )
        if employee_exists is None:
            return [], 0.0

        emp_pols = (
            await self.session.execute(
                select(EmployeeLeavePolicy)
                .where(
                    and_(
                        EmployeeLeavePolicy.employee_id == employee_id,
                        or_(EmployeeLeavePolicy.effective_from.is_(None), EmployeeLeavePolicy.effective_from <= ref_date),
                        or_(EmployeeLeavePolicy.effective_to.is_(None), EmployeeLeavePolicy.effective_to >= ref_date),
                    )
                )
                .order_by(EmployeeLeavePolicy.effective_from.desc().nullslast(), EmployeeLeavePolicy.created_at.desc())
            )
        ).scalars().all()

        lb_rows = (
            await self.session.execute(
                select(LeaveBalance)
                .where(
                    and_(
                        LeaveBalance.company_id == cid,
                        LeaveBalance.employee_id == employee_id,
                        or_(LeaveBalance.year == ref_year, LeaveBalance.year.is_(None)),
                    )
                )
                .order_by(LeaveBalance.year.desc().nullslast())
            )
        ).scalars().all()

        pending_rows = (
            await self.session.execute(
                select(
                    LeaveRequest.leave_type,
                    func.coalesce(func.sum(LeaveRequest.total_days), Decimal("0.0")),
                )
                .where(
                    and_(
                        LeaveRequest.employee_id == employee_id,
                        func.upper(LeaveRequest.status) == "PENDING",
                    )
                )
                .group_by(LeaveRequest.leave_type)
            )
        ).fetchall()
        pending_map: Dict[str, float] = {}
        for lt, psum in pending_rows:
            norm = normalize_leave_type(str(lt or ""))
            pending_map[norm] = pending_map.get(norm, 0.0) + float(psum or 0.0)

        comp_off_days = float(
            (
                await self.session.execute(
                    select(func.coalesce(func.sum(CompOffLedger.credit_days), Decimal("0.0"))).where(
                        and_(
                            CompOffLedger.company_id == cid,
                            CompOffLedger.employee_id == employee_id,
                            CompOffLedger.status.in_(("EARNED", "AVAILABLE")),
                            or_(CompOffLedger.expiry_date.is_(None), CompOffLedger.expiry_date >= ref_date),
                        )
                    )
                )
            ).scalar()
            or 0.0
        )

        # Build canonical map preferring explicit EmployeeLeavePolicy, then LeaveBalance, then active company LeavePolicy
        by_type: Dict[str, Dict[str, Any]] = {}

        for ep in emp_pols:
            ltype = normalize_leave_type(ep.leave_type)
            if ltype in by_type:
                continue
            alloc = float(ep.total_days or 0.0)
            used = float(ep.used_days or 0.0)
            pend = pending_map.get(ltype, 0.0)
            rem = max(0.0, alloc - used - pend)
            by_type[ltype] = {
                "_raw_available_days": alloc - used - pend,
                "leave_type": ltype,
                "allocated_days": round(alloc, 1),
                "carried_forward_days": 0.0,
                "used_days": round(used, 1),
                "pending_days": round(pend, 1),
                "remaining_days": round(rem, 1),
                "carry_forward": bool(ep.carry_forward),
                "configured_in_db": True,
                "_policy_overrides": {
                    "min_advance_notice_days": ep.min_advance_notice_days,
                    "max_team_absent_pct": float(ep.max_team_absent_pct) if ep.max_team_absent_pct is not None else None,
                    "check_holiday_roster_clash": ep.check_holiday_roster_clash,
                    "sandwich_rule_enabled": ep.sandwich_rule_enabled,
                },
            }

        for lb in lb_rows:
            ltype = normalize_leave_type(lb.leave_type)
            alloc = float(lb.allocated_days or 0.0)
            cf = float(lb.carried_forward_days or 0.0)
            used = float(lb.used_days or 0.0)
            pend = pending_map.get(ltype, 0.0)
            if ltype in by_type:
                # Enrich carry-forward if EmployeeLeavePolicy didn't track carried_forward separately
                if cf > 0 and by_type[ltype]["carried_forward_days"] == 0.0:
                    by_type[ltype]["carried_forward_days"] = round(cf, 1)
                continue
            base_rem = float(lb.remaining_days)
            rem = max(0.0, base_rem - pend)
            by_type[ltype] = {
                "_raw_available_days": base_rem - pend,
                "leave_type": ltype,
                "allocated_days": round(alloc, 1),
                "carried_forward_days": round(cf, 1),
                "used_days": round(used, 1),
                "pending_days": round(pend, 1),
                "remaining_days": round(rem, 1),
                "carry_forward": cf > 0.0,
                "configured_in_db": True,
                "_policy_overrides": {},
            }

        # A company policy describes a possible entitlement, not an employee
        # allocation. Never present it as an available personal balance.

        return list(by_type.values()), round(comp_off_days, 1)

    async def get_upcoming_leaves(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        from_date: Optional[date] = None,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return []
        start_from = from_date or date.today()
        filters = self._emp_filters(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
        )
        filters.extend([
            LeaveRequest.end_date >= start_from,
            func.upper(LeaveRequest.status).in_(("APPROVED", "PENDING")),
        ])
        rows = (
            await self.session.execute(
                select(
                    LeaveRequest.id,
                    LeaveRequest.employee_id,
                    LeaveRequest.leave_type,
                    LeaveRequest.start_date,
                    LeaveRequest.end_date,
                    LeaveRequest.total_days,
                    LeaveRequest.status,
                    Employee.first_name,
                    Employee.last_name,
                    Employee.department,
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(and_(*filters))
                .order_by(LeaveRequest.start_date.asc(), LeaveRequest.created_at.asc())
                .limit(limit)
            )
        ).fetchall()

        return [
            {
                "id": str(r.id),
                "employee_id": str(r.employee_id),
                "employee_name": f"{r.first_name or ''} {r.last_name or ''}".strip() or "Employee",
                "department": str(r.department or "General"),
                "leave_type": r.leave_type,
                "start_date": r.start_date.isoformat(),
                "end_date": r.end_date.isoformat(),
                "total_days": float(r.total_days or 0),
                "status": str(r.status or "PENDING").upper(),
            }
            for r in rows
        ]

    async def get_dashboard_kpis(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        holidays: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Compute real KPI counts, approval latency, and team availability using single-pass SQL."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return {
                "total_employees": 0,
                "total_leaves": 0,
                "pending_leave_requests": 0,
                "approved_requests": 0,
                "rejected_requests": 0,
                "approval_suggestions_count": 0,
                "leave_conflicts_count": 0,
                "team_availability_percentage": None,
                "average_approval_time_hours": None,
                "average_leave_days": None,
                "employees_on_leave_today": 0,
            }

        total_employees = await self.get_total_active_employees(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
        )

        today = date.today()
        req_filters = [
            Employee.company_id == cid,
            Employee.is_deleted == False,  # noqa: E712
        ]
        if allowed_employee_ids is not None:
            req_filters.append(Employee.id.in_(list(allowed_employee_ids)))
        if department_id is not None:
            req_filters.append(Employee.department_id == department_id)

        status_up = func.upper(LeaveRequest.status)
        agg_stmt = (
            select(
                func.count(LeaveRequest.id),
                func.coalesce(func.sum(case((status_up == "PENDING", 1), else_=0)), 0),
                func.coalesce(func.sum(case((status_up == "APPROVED", 1), else_=0)), 0),
                func.coalesce(func.sum(case((status_up == "REJECTED", 1), else_=0)), 0),
                func.count(
                    func.distinct(
                        case(
                            (
                                and_(
                                    status_up == "APPROVED",
                                    LeaveRequest.start_date <= today,
                                    LeaveRequest.end_date >= today,
                                ),
                                LeaveRequest.employee_id,
                            ),
                            else_=None,
                        )
                    )
                ),
                func.avg(LeaveRequest.total_days),
                func.avg(
                    case(
                        (
                            and_(
                                LeaveRequest.reviewed_at.is_not(None),
                                LeaveRequest.reviewed_at >= LeaveRequest.created_at,
                            ),
                            extract("epoch", LeaveRequest.reviewed_at - LeaveRequest.created_at) / 3600.0,
                        ),
                        else_=None,
                    )
                ),
            )
            .select_from(LeaveRequest)
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .where(and_(*req_filters))
        )
        row = (await self.session.execute(agg_stmt)).first()
        total_leaves = int((row[0] if row else 0) or 0)
        pending_cnt = int((row[1] if row else 0) or 0)
        approved_cnt = int((row[2] if row else 0) or 0)
        rejected_cnt = int((row[3] if row else 0) or 0)
        today_on_leave = int((row[4] if row else 0) or 0)
        avg_leave_days = _safe_round(row[5] if row else None, 1)
        avg_approval_hrs = _safe_round(row[6] if row else None, 1)

        availability = await self.get_team_availability(
            cid, allowed_employee_ids=allowed_employee_ids, department_id=department_id
        )
        avail_pct = availability["availability_percentage"]

        # Compute real conflict count from actual overlapping requests
        conflicts = await self.get_leave_conflicts(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            holidays=holidays,
        )

        return {
            "total_employees": total_employees,
            "total_leaves": total_leaves,
            "pending_leave_requests": pending_cnt,
            "approved_requests": approved_cnt,
            "rejected_requests": rejected_cnt,
            "approval_suggestions_count": 0,
            "leave_conflicts_count": len(conflicts),
            "team_availability_percentage": avail_pct,
            "average_approval_time_hours": avg_approval_hrs,
            "average_leave_days": avg_leave_days,
            "employees_on_leave_today": today_on_leave,
        }

    async def get_leave_distribution(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        employee_id: Optional[uuid.UUID] = None,
        leave_type: Optional[str] = None,
        leave_status: str = "APPROVED",
        location: Optional[str] = None,
        reporting_manager_id: Optional[uuid.UUID] = None,
    ) -> List[Dict[str, Any]]:
        """Compute actual leave distribution from LeaveRequest rows; returns [] if none exist."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return []

        filters = [
            Employee.company_id == cid,
            Employee.is_deleted == False,  # noqa: E712
        ]
        if allowed_employee_ids is not None:
            filters.append(Employee.id.in_(list(allowed_employee_ids)))
        if department_id is not None:
            filters.append(Employee.department_id == department_id)
        if location is not None:
            filters.append(Employee.work_location == location)
        if reporting_manager_id is not None:
            filters.append(or_(Employee.reporting_manager_id == reporting_manager_id,
                               Employee.manager_id == reporting_manager_id))
        if employee_id is not None:
            filters.append(Employee.id == employee_id)
        if leave_type is not None:
            filters.append(LeaveRequest.leave_type == leave_type)
        filters.append(LeaveRequest.status == leave_status)
        if start_date is not None:
            filters.append(LeaveRequest.start_date >= start_date)
        if end_date is not None:
            filters.append(LeaveRequest.start_date <= end_date)

        rows = (
            await self.session.execute(
                select(
                    LeaveRequest.leave_type,
                    func.count(LeaveRequest.id),
                    func.coalesce(func.sum(LeaveRequest.total_days), Decimal("0.0")),
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(and_(*filters))
                .group_by(LeaveRequest.leave_type)
                .order_by(func.count(LeaveRequest.id).desc())
            )
        ).fetchall()

        if not rows:
            return []

        merged: Dict[str, List[Any]] = {}
        for raw_type, cnt_raw, days_raw in rows:
            ltype = normalize_leave_type(str(raw_type or "Other"))
            bucket = merged.setdefault(ltype, [0, 0.0])
            bucket[0] += int(cnt_raw or 0)
            bucket[1] += float(days_raw or 0.0)

        total_cnt = sum(v[0] for v in merged.values())
        if total_cnt <= 0:
            return []

        return [
            {
                "leave_type": ltype,
                "count": cnt,
                "percentage": round((cnt / total_cnt) * 100.0, 1),
                "days_taken": round(days, 1),
            }
            for ltype, (cnt, days) in sorted(merged.items(), key=lambda x: x[1][0], reverse=True)
        ]

    async def get_team_availability(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        target_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        """Compute real department and shift availability from active employees and approved leaves today."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return {
                "total_employees": 0,
                "available_count": 0,
                "on_leave_count": 0,
                "availability_percentage": None,
                "target_date": target_date or date.today(),
                "department_breakdown": [],
                "shift_breakdown": [],
            }

        emp_filters = self._emp_filters(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
        )
        emp_rows = (
            await self.session.execute(
                select(Employee.id, Employee.department, Employee.shift,
                       Employee.joining_date, Employee.deactivated_at, Employee.branch_id).where(and_(*emp_filters))
            )
        ).fetchall()

        total_emp = len(emp_rows)
        if total_emp == 0:
            return {
                "total_employees": 0,
                "available_count": 0,
                "on_leave_count": 0,
                "availability_percentage": None,
                "target_date": target_date or date.today(),
                "department_breakdown": [],
                "shift_breakdown": [],
            }

        today = target_date or date.today()
        if abs((today - date.today()).days) > 366:
            raise BadRequestException(message="Availability date must be within one year of today.")
        # Also map active effective-dated shift assignments where Employee.shift is null
        emp_ids = [r.id for r in emp_rows]
        shift_map: Dict[uuid.UUID, str] = {}
        assign_rows = (
            await self.session.execute(
                select(EmployeeShiftAssignment.employee_id, Shift.name, Shift.working_days)
                .select_from(EmployeeShiftAssignment)
                .join(Shift, EmployeeShiftAssignment.shift_id == Shift.id)
                .where(
                    and_(
                        EmployeeShiftAssignment.company_id == cid,
                        Shift.company_id == cid,
                        Shift.is_active.is_(True),
                        Shift.deleted_at.is_(None),
                        EmployeeShiftAssignment.employee_id.in_(emp_ids),
                        EmployeeShiftAssignment.effective_from <= today,
                        or_(
                            EmployeeShiftAssignment.effective_to.is_(None),
                            EmployeeShiftAssignment.effective_to >= today,
                        ),
                    )
                )
                .order_by(EmployeeShiftAssignment.effective_from.desc())
            )
        ).fetchall()
        schedule_map: Dict[uuid.UUID, List[str]] = {}
        for eid, sname, working_days in assign_rows:
            if eid not in shift_map and sname:
                shift_map[eid] = str(sname).strip()
                schedule_map[eid] = _normalize_working_days(working_days)

        named_shift_rows = (await self.session.execute(
            select(Shift.name, Shift.working_days).where(
                Shift.company_id == cid, Shift.is_active.is_(True), Shift.deleted_at.is_(None)
            )
        )).fetchall()
        named_schedules = {str(name).strip().lower(): _normalize_working_days(days)
                           for name, days in named_shift_rows}
        company_days = (await self.get_company_leave_rules(cid))["settings"]["working_days"]
        holiday_rows = (await self.session.execute(
            select(HolidayCalendar.branch_id, HolidayCalendar.department,
                   HolidayCalendar.branch, HolidayCalendar.country, HolidayCalendar.state)
            .where(HolidayCalendar.company_id == cid,
                   HolidayCalendar.holiday_date == today,
                   HolidayCalendar.is_archived.is_(False))
        )).fetchall()
        leave_rows = (await self.session.execute(
            select(LeaveRequest.employee_id, LeaveRequest.status,
                   LeaveRequest.duration_type, LeaveRequest.half_day_dates)
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .where(and_(*emp_filters,
                        LeaveRequest.status.in_(("APPROVED", "PENDING")),
                        LeaveRequest.start_date <= today,
                        LeaveRequest.end_date >= today))
        )).fetchall()
        from app.attendance.models.attendance import Attendance
        attendance_rows = (await self.session.execute(
            select(Attendance.employee_id, Attendance.status, Attendance.punch_verified_by)
            .where(Attendance.company_id == cid, Attendance.date == today,
                   Attendance.employee_id.in_(emp_ids))
        )).fetchall() if today <= date.today() else []
        actual_present_ids = {r.employee_id for r in attendance_rows
                              if str(r.status).lower() == "present" and r.punch_verified_by != "LEAVE_APPROVAL"}

        def is_holiday(branch_id: uuid.UUID | None, department: str | None) -> bool:
            for h in holiday_rows:
                if h.branch or h.country or h.state:
                    continue  # No reliable employee geography mapping here.
                if h.branch_id is not None and h.branch_id != branch_id:
                    continue
                if h.department is not None and str(h.department).lower() != str(department or "").lower():
                    continue
                return True
            return False

        scheduled_ids: set[uuid.UUID] = set()
        holiday_count = weekly_off_count = unknown_schedule = 0
        shift_for: Dict[uuid.UUID, str] = {}
        dept_for: Dict[uuid.UUID, str] = {}
        for eid, dept, emp_shift, joined, deactivated, branch_id in emp_rows:
            if joined and joined > today or deactivated and deactivated.date() <= today:
                continue
            dname = str(dept or "General").strip() or "General"
            dept_for[eid] = dname
            sname = (str(emp_shift).strip() if emp_shift else "") or shift_map.get(eid, "")
            shift_for[eid] = sname
            days = schedule_map.get(eid) or named_schedules.get(sname.lower()) or company_days
            if not days:
                unknown_schedule += 1
                continue
            if today.strftime("%A") not in days:
                weekly_off_count += 1
                continue
            if is_holiday(branch_id, dept):
                holiday_count += 1
                continue
            scheduled_ids.add(eid)

        approved_fraction: Dict[uuid.UUID, Decimal] = {}
        pending_fraction: Dict[uuid.UUID, Decimal] = {}
        full_count = half_count = pending_count = 0
        for r in leave_rows:
            if r.employee_id not in scheduled_ids:
                continue
            halves = {str(d) for d in (r.half_day_dates or [])}
            fraction = Decimal("0.5") if r.duration_type in ("HALF_DAY", "FIRST_HALF", "SECOND_HALF") or today.isoformat() in halves else Decimal("1")
            target = approved_fraction if r.status == "APPROVED" else pending_fraction
            target[r.employee_id] = min(Decimal("1"), target.get(r.employee_id, Decimal("0")) + fraction)
            if r.status == "APPROVED":
                if fraction == Decimal("1"):
                    full_count += 1
                else:
                    half_count += 1
            else:
                pending_count += 1

        capacity = Decimal(len(scheduled_ids))
        approved_impact = sum(approved_fraction.values(), Decimal("0"))
        pending_impact = sum((min(Decimal("1") - approved_fraction.get(eid, Decimal("0")), value)
                              for eid, value in pending_fraction.items()), Decimal("0"))
        available = capacity - approved_impact
        projected = available - pending_impact
        dept_capacity: Dict[str, list[Decimal]] = {}
        shift_capacity: Dict[str, list[Decimal]] = {}
        for eid in scheduled_ids:
            for bucket, key in ((dept_capacity, dept_for[eid]), (shift_capacity, shift_for[eid])):
                vals = bucket.setdefault(key or "Unassigned", [Decimal("0"), Decimal("0")])
                vals[0] += 1
                vals[1] += approved_fraction.get(eid, Decimal("0"))

        dept_stats: Dict[str, List[int]] = {}
        shift_stats: Dict[str, List[int]] = {}
        for eid, dept, emp_shift, *_ in emp_rows:
            dname = (str(dept).strip() if dept else "") or "General"
            is_away = 1 if eid in approved_fraction else 0
            dbkt = dept_stats.setdefault(dname, [0, 0])
            dbkt[0] += 1
            dbkt[1] += is_away

            sname = (str(emp_shift).strip() if emp_shift else "") or shift_map.get(eid)
            if sname:
                sbkt = shift_stats.setdefault(sname, [0, 0])
                sbkt[0] += 1
                sbkt[1] += is_away

        dept_breakdown = [
            {
                "department": dname,
                "headcount": tot,
                "on_leave": away,
                "available_pct": round(((tot - away) / tot) * 100.0, 1) if tot > 0 else 0.0,
            }
            for dname, (tot, away) in sorted(dept_stats.items(), key=lambda x: x[1][0], reverse=True)
        ]
        shift_breakdown = [
            {
                "shift": sname,
                "headcount": tot,
                "on_leave": away,
                "available_pct": round(((tot - away) / tot) * 100.0, 1) if tot > 0 else 0.0,
            }
            for sname, (tot, away) in sorted(shift_stats.items(), key=lambda x: x[1][0], reverse=True)
        ]

        for item in dept_breakdown:
            scheduled, away = dept_capacity.get(item["department"], [Decimal("0"), Decimal("0")])
            item["scheduled_capacity"] = float(scheduled)
            item["approved_leave_impact"] = float(away)
            item["on_leave"] = sum(1 for eid in approved_fraction if dept_for.get(eid) == item["department"])
            item["available_pct"] = round(float((scheduled - away) / scheduled * 100), 1) if scheduled else None
        for item in shift_breakdown:
            scheduled, away = shift_capacity.get(item["shift"], [Decimal("0"), Decimal("0")])
            item["scheduled_capacity"] = float(scheduled)
            item["approved_leave_impact"] = float(away)
            item["on_leave"] = sum(1 for eid in approved_fraction if (shift_for.get(eid) or "Unassigned") == item["shift"])
            item["available_pct"] = round(float((scheduled - away) / scheduled * 100), 1) if scheduled else None
        on_leave_count = len(approved_fraction)
        avail_count = len(scheduled_ids) - sum(value == Decimal("1") for value in approved_fraction.values())
        return {
            "total_employees": total_emp,
            "target_date": today,
            "available_count": avail_count,
            "on_leave_count": on_leave_count,
            "availability_percentage": round(float(available / capacity * 100), 1) if capacity else None,
            "projected_availability_percentage": round(float(projected / capacity * 100), 1) if capacity else None,
            "status": "AVAILABLE" if capacity else "NOT_APPLICABLE",
            "scheduled_employees": len(scheduled_ids),
            "scheduled_capacity": float(capacity),
            "available_capacity": float(available),
            "approved_full_day_leave": full_count,
            "approved_half_day_leave": half_count,
            "pending_leave": pending_count,
            "pending_capacity_impact": float(pending_impact),
            "weekly_offs": weekly_off_count,
            "holidays": holiday_count,
            "unknown_schedule": unknown_schedule,
            "actual_present": len(actual_present_ids & scheduled_ids),
            "unknown_attendance": len(scheduled_ids - set(approved_fraction) - actual_present_ids),
            "calculated_at": datetime.now(timezone.utc).isoformat(),
            "department_breakdown": dept_breakdown,
            "shift_breakdown": shift_breakdown,
        }

    async def get_pending_leave_requests(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        holidays: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch pending requests with deterministic facts, not fabricated AI recommendations."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return []

        emp_filters = self._emp_filters(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
        )
        pending_rows = (
            await self.session.execute(
                select(
                    LeaveRequest.id,
                    LeaveRequest.employee_id,
                    LeaveRequest.leave_type,
                    LeaveRequest.start_date,
                    LeaveRequest.end_date,
                    LeaveRequest.total_days,
                    Employee.first_name,
                    Employee.last_name,
                    Employee.department,
                    Employee.reporting_manager_id,
                    Employee.manager_id,
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(and_(*emp_filters, func.upper(LeaveRequest.status) == "PENDING"))
                .order_by(LeaveRequest.start_date.asc(), LeaveRequest.created_at.desc())
            )
        ).fetchall()

        if not pending_rows:
            return []

        emp_ids = list({r.employee_id for r in pending_rows})
        rules = await self.get_company_leave_rules(cid)
        comp_pol_map: Dict[str, Dict[str, Any]] = {
            normalize_leave_type(p["leave_type"]): p for p in rules["policies"]
        }

        # Batch fetch EmployeeLeavePolicy and LeaveBalance
        ep_rows = (
            await self.session.execute(
                select(EmployeeLeavePolicy).where(EmployeeLeavePolicy.employee_id.in_(emp_ids))
            )
        ).scalars().all()
        ep_map: Dict[Tuple[uuid.UUID, str], EmployeeLeavePolicy] = {}
        for ep in ep_rows:
            ep_map[(ep.employee_id, normalize_leave_type(ep.leave_type))] = ep

        lb_rows = (
            await self.session.execute(
                select(LeaveBalance).where(
                    and_(LeaveBalance.company_id == cid, LeaveBalance.employee_id.in_(emp_ids))
                )
            )
        ).scalars().all()
        lb_map: Dict[Tuple[uuid.UUID, str], LeaveBalance] = {}
        for lb in lb_rows:
            lb_map[(lb.employee_id, normalize_leave_type(lb.leave_type))] = lb
        reservation_rows = (await self.session.execute(
            select(LeaveRequest.employee_id, LeaveRequest.leave_type,
                   func.coalesce(func.sum(LeaveRequest.total_days), Decimal("0")))
            .where(LeaveRequest.employee_id.in_(emp_ids), LeaveRequest.status == "PENDING")
            .group_by(LeaveRequest.employee_id, LeaveRequest.leave_type)
        )).fetchall()
        reservations = {(eid, normalize_leave_type(kind)): Decimal(str(days or 0))
                        for eid, kind, days in reservation_rows}

        # Fetch company-wide active leave dates & department headcount for real availability math
        dept_counts_rows = (
            await self.session.execute(
                select(
                    Employee.department,
                    func.count(Employee.id),
                )
                .where(and_(*emp_filters))
                .group_by(Employee.department)
            )
        ).fetchall()
        dept_headcount: Dict[str, int] = {}
        for dname, cnt in dept_counts_rows:
            k = (str(dname).strip() if dname else "") or "General"
            dept_headcount[k] = dept_headcount.get(k, 0) + int(cnt or 0)

        min_s = min(r.start_date for r in pending_rows)
        max_e = max(r.end_date for r in pending_rows)
        active_leaves = (
            await self.session.execute(
                select(
                    LeaveRequest.id,
                    LeaveRequest.employee_id,
                    LeaveRequest.start_date,
                    LeaveRequest.end_date,
                    Employee.department,
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(
                    and_(
                        *emp_filters,
                        func.upper(LeaveRequest.status).in_(("APPROVED", "PENDING")),
                        LeaveRequest.start_date <= max_e,
                        LeaveRequest.end_date >= min_s,
                    )
                )
            )
        ).fetchall()

        if holidays is None:
            holidays = await self.get_company_holidays(cid, start_date=min_s, end_date=max_e)
        holiday_dates = {date.fromisoformat(h["holiday_date"]) for h in holidays}

        items: List[Dict[str, Any]] = []
        for r in pending_rows:
            emp_name = f"{r.first_name or ''} {r.last_name or ''}".strip() or "Employee"
            dept_name = str(r.department or "General").strip() or "General"
            norm_type = normalize_leave_type(r.leave_type)
            req_days = float(r.total_days or 0.0)

            ep = ep_map.get((r.employee_id, norm_type))
            lb = lb_map.get((r.employee_id, norm_type))
            cp = comp_pol_map.get(norm_type)

            rem_days: Optional[float] = None
            if ep is not None:
                rem_days = round(max(0.0, float(Decimal(str(ep.total_days or 0))
                                              - Decimal(str(ep.used_days or 0))
                                              - reservations.get((r.employee_id, norm_type), Decimal("0"))
                                              + Decimal(str(r.total_days or 0)))), 1)
            elif lb is not None:
                rem_days = round(max(0.0, float(Decimal(str(lb.remaining_days))
                                              - reservations.get((r.employee_id, norm_type), Decimal("0"))
                                              + Decimal(str(r.total_days or 0)))), 1)
            # A company template does not establish an employee allocation.

            dept_tot = dept_headcount.get(dept_name, 0)
            overlapping_colleagues = {
                al.employee_id
                for al in active_leaves
                if al.employee_id != r.employee_id
                and (str(al.department or "General").strip() or "General") == dept_name
                and _dates_overlap(r.start_date, r.end_date, al.start_date, al.end_date)
            }
            if dept_tot > 0:
                away = 1 + len(overlapping_colleagues)
                team_avail_pct = round(max(0.0, ((dept_tot - away) / dept_tot) * 100.0), 1)
            else:
                team_avail_pct = None

            mgr_id = r.reporting_manager_id or r.manager_id
            mgr_away = bool(
                mgr_id
                and any(
                    al.employee_id == mgr_id and _dates_overlap(r.start_date, r.end_date, al.start_date, al.end_date)
                    for al in active_leaves
                )
            )
            holiday_hits = [d for d in holiday_dates if r.start_date <= d <= r.end_date]

            max_absent_pct = (
                float(ep.max_team_absent_pct)
                if ep and ep.max_team_absent_pct is not None
                else float(cp.get("max_team_absent_pct", 100.0))
                if cp
                else 100.0
            )
            absent_pct = (100.0 - team_avail_pct) if team_avail_pct is not None else 0.0

            reasons: List[str] = []
            if rem_days is None:
                reasons.append("No configured leave balance record found for this leave type.")
            elif rem_days < req_days and not rules["settings"]["allow_negative_balance"]:
                reasons.append(f"Insufficient balance ({rem_days:.1f} days remaining for {req_days:.1f} requested days).")
            else:
                if overlapping_colleagues:
                    reasons.append(f"{len(overlapping_colleagues)} colleague(s) in {dept_name} overlap these dates.")
                if mgr_away:
                    reasons.append("Reporting manager is also scheduled on leave during this period.")
                if absent_pct > max_absent_pct:
                    reasons.append(f"Department absence ({absent_pct:.1f}%) exceeds policy limit ({max_absent_pct:.0f}%).")
                if not reasons:
                    reasons.append("No balance or team coverage conflict was identified by the available checks.")

            if holiday_hits:
                reasons.append(f"Overlaps {len(holiday_hits)} company holiday(s).")

            items.append({
                "leave_request_id": r.id,
                "employee_id": r.employee_id,
                "employee_name": emp_name,
                "department": dept_name,
                "leave_type": norm_type,
                "start_date": r.start_date.isoformat(),
                "end_date": r.end_date.isoformat(),
                "total_days": req_days,
                "recommendation": "MANUAL_REVIEW_REQUIRED",
                "confidence_score": None,
                "analysis_source": "DETERMINISTIC_ONLY",
                "reason": "Deterministic checks only; no AI recommendation was generated. " + " ".join(reasons),
                "leave_balance_remaining": rem_days,
                "team_availability_pct": team_avail_pct,
            })

        return items

    async def get_leave_conflicts(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        holidays: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """Detect real overlapping leaves within same department, manager absence overlaps, and holiday clashes."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return []

        emp_filters = self._emp_filters(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
        )
        req_filters: List[Any] = [
            *emp_filters,
            func.upper(LeaveRequest.status).in_(("PENDING", "APPROVED")),
        ]
        if start_date is not None:
            req_filters.append(LeaveRequest.end_date >= start_date)
        if end_date is not None:
            req_filters.append(LeaveRequest.start_date <= end_date)
        else:
            # Focus conflict check on active/future requests (or recent 30 days)
            req_filters.append(LeaveRequest.end_date >= date.today() - timedelta(days=30))

        rows = (
            await self.session.execute(
                select(
                    LeaveRequest.id,
                    LeaveRequest.employee_id,
                    LeaveRequest.start_date,
                    LeaveRequest.end_date,
                    LeaveRequest.status,
                    Employee.first_name,
                    Employee.last_name,
                    Employee.department,
                    Employee.reporting_manager_id,
                    Employee.manager_id,
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(and_(*req_filters))
                .order_by(LeaveRequest.start_date.asc(), LeaveRequest.created_at.asc())
            )
        ).fetchall()

        if not rows:
            return []

        if holidays is None:
            min_s = min(r.start_date for r in rows)
            max_e = max(r.end_date for r in rows)
            holidays = await self.get_company_holidays(cid, start_date=min_s, end_date=max_e)

        parsed_holidays = [(date.fromisoformat(h["holiday_date"]), h["name"]) for h in holidays]

        conflicts: List[Dict[str, Any]] = []
        seen_pairs: set[Tuple[str, str, str]] = set()
        by_emp_id: Dict[uuid.UUID, List[Any]] = defaultdict(list)
        for r in rows:
            by_emp_id[r.employee_id].append(r)

        def _name(r: Any) -> str:
            return f"{r.first_name or ''} {r.last_name or ''}".strip() or "Employee"

        # 1. Real same-department date overlap
        for i in range(len(rows)):
            a = rows[i]
            dept_a = (str(a.department or "General").strip() or "General")
            for j in range(i + 1, len(rows)):
                b = rows[j]
                if a.employee_id == b.employee_id:
                    continue
                dept_b = (str(b.department or "General").strip() or "General")
                if dept_a.lower() != dept_b.lower():
                    continue
                if not _dates_overlap(a.start_date, a.end_date, b.start_date, b.end_date):
                    continue
                pair_key = ("OVERLAP", min(str(a.id), str(b.id)), max(str(a.id), str(b.id)))
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)
                ov_start = max(a.start_date, b.start_date).isoformat()
                ov_end = min(a.end_date, b.end_date).isoformat()
                sev = "HIGH" if ("PENDING" in (a.status.upper(), b.status.upper())) else "MEDIUM"
                conflicts.append({
                    "id": a.id,
                    "conflict_type": "SAME_TEAM_OVERLAP",
                    "severity": sev,
                    "affected_employees": [_name(a), _name(b)],
                    "description": (
                        f"{_name(a)} and {_name(b)} in {dept_a} have overlapping leave dates "
                        f"({ov_start} to {ov_end})."
                    ),
                    "suggested_resolution": "Stagger overlapping dates or assign backup coverage in the department.",
                })

            # 2. Reporting manager also on leave
            mgr_id = a.reporting_manager_id or a.manager_id
            if mgr_id and mgr_id in by_emp_id:
                for mgr_leave in by_emp_id[mgr_id]:
                    if _dates_overlap(a.start_date, a.end_date, mgr_leave.start_date, mgr_leave.end_date):
                        mkey = ("MANAGER", str(a.id), str(mgr_leave.id))
                        if mkey in seen_pairs:
                            continue
                        seen_pairs.add(mkey)
                        conflicts.append({
                            "id": a.id,
                            "conflict_type": "MANAGER_UNAVAILABLE",
                            "severity": "MEDIUM",
                            "affected_employees": [_name(a), _name(mgr_leave)],
                            "description": (
                                f"{_name(a)}'s requested leave overlaps with reporting manager "
                                f"{_name(mgr_leave)}'s scheduled leave."
                            ),
                            "suggested_resolution": "Route approval and handover responsibilities to a delegate approver.",
                        })

            # 3. Holiday overlap (only flag PENDING requests intersecting a company holiday)
            if str(a.status or "").upper() == "PENDING" and parsed_holidays:
                hit_hols = [hname for hdt, hname in parsed_holidays if a.start_date <= hdt <= a.end_date]
                if hit_hols:
                    conflicts.append({
                        "id": a.id,
                        "conflict_type": "HOLIDAY_OVERLAP",
                        "severity": "LOW",
                        "affected_employees": [_name(a)],
                        "description": (
                            f"{_name(a)}'s pending request ({a.start_date} to {a.end_date}) spans "
                            f"company holiday(s): {', '.join(hit_hols[:3])}."
                        ),
                        "suggested_resolution": "Verify whether sandwich rules apply or deduct non-holiday days only.",
                    })

        return conflicts

    async def get_forecast(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        group_by: str = "weekly",
        weeks_ahead: int = 12,
        days_ahead: Optional[int] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        """Separate confirmed leave, pending demand and qualified historical estimates."""
        cid = self._require_company_id(company_id)
        today = date.today()
        horizon_start = start_date or today
        horizon_end = end_date or horizon_start + timedelta(days=(days_ahead or weeks_ahead * 7) - 1)
        if horizon_start < today or horizon_end < horizon_start or (horizon_end - horizon_start).days > 365:
            raise BadRequestException(message="Forecast range must be a future interval of at most 366 days.")
        if group_by not in ("daily", "weekly", "monthly"):
            raise BadRequestException(message="group_by must be daily, weekly, or monthly.")
        period = f"{horizon_start.isoformat()} to {horizon_end.isoformat()}"
        empty = {
            "period": period, "group_by": group_by, "has_data": False, "data": [],
            "status": "INSUFFICIENT_DATA", "historical_request_count": 0,
            "data_coverage": {"historical_requests": 0, "years_with_history": 0},
            "last_updated": datetime.now(timezone.utc).isoformat(),
        }
        if self._empty_scope(allowed_employee_ids):
            return empty
        emp_filters = self._emp_filters(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
        )

        # 1. Actual upcoming APPROVED/PENDING leave requests
        upcoming_rows = (
            await self.session.execute(
                select(
                    LeaveRequest.id,
                    LeaveRequest.start_date,
                    LeaveRequest.end_date,
                    LeaveRequest.total_days,
                    LeaveRequest.status,
                    LeaveRequest.employee_id,
                    Employee.department,
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(
                    and_(
                        *emp_filters,
                        func.upper(LeaveRequest.status).in_(("APPROVED", "PENDING")),
                        LeaveRequest.start_date <= horizon_end,
                        LeaveRequest.end_date >= horizon_start,
                    )
                )
            )
        ).fetchall()

        # 2. Historical monthly average leave days per calendar month from prior periods
        hist_rows = (
            await self.session.execute(
                select(
                    extract("month", LeaveRequest.start_date),
                    func.coalesce(func.sum(LeaveRequest.total_days), Decimal("0.0")),
                    func.count(func.distinct(extract("year", LeaveRequest.start_date))),
                    func.count(LeaveRequest.id),
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(
                    and_(
                        *emp_filters,
                        func.upper(LeaveRequest.status) == "APPROVED",
                        LeaveRequest.start_date < today,
                        LeaveRequest.start_date >= today - timedelta(days=730),
                    )
                )
                .group_by(extract("month", LeaveRequest.start_date))
            )
        ).fetchall()
        hist_count = sum(int(row[3] or 0) for row in hist_rows)
        qualified = hist_count >= 12 and sum(1 for row in hist_rows if int(row[2] or 0) >= 2) >= 3
        hist_daily_avg: Dict[int, Decimal] = {}
        if qualified:
            for month, days, years, _ in hist_rows:
                hist_daily_avg[int(month)] = Decimal(str(days or 0)) / Decimal(int(years)) / Decimal("30.44")

        buckets: List[Tuple[date, date]] = []
        cursor = horizon_start
        while cursor <= horizon_end:
            if group_by == "daily":
                bucket_end = cursor
            elif group_by == "monthly":
                next_month = date(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1)
                bucket_end = min(horizon_end, next_month - timedelta(days=1))
            else:
                bucket_end = min(horizon_end, cursor + timedelta(days=6))
            buckets.append((cursor, bucket_end))
            cursor = bucket_end + timedelta(days=1)
        points: List[Dict[str, Any]] = []
        for idx, (w_start, w_end) in enumerate(buckets):
            label = w_start.isoformat() if group_by == "daily" else f"{w_start.isoformat()} to {w_end.isoformat()}"
            confirmed_days = Decimal("0")
            confirmed_ids: set[uuid.UUID] = set()
            pending_ids: set[uuid.UUID] = set()
            dept_days: Dict[str, Decimal] = {}
            for r in upcoming_rows:
                if _dates_overlap(w_start, w_end, r.start_date, r.end_date):
                    span = Decimal((r.end_date - r.start_date).days + 1)
                    overlap = Decimal((min(w_end, r.end_date) - max(w_start, r.start_date)).days + 1)
                    days = Decimal(str(r.total_days or 0)) * overlap / span
                    if r.status.upper() == "APPROVED":
                        confirmed_days += days
                        confirmed_ids.add(r.employee_id)
                        dname = (str(r.department or "General").strip() or "General")
                        dept_days[dname] = dept_days.get(dname, Decimal("0")) + days
                    else:
                        pending_ids.add(r.id)
            predicted = None
            if qualified:
                baseline = sum((hist_daily_avg.get((w_start + timedelta(days=n)).month, Decimal("0"))
                                for n in range((w_end - w_start).days + 1)), Decimal("0"))
                predicted = max(Decimal("0"), baseline - confirmed_days)
            expected = confirmed_days + (predicted or Decimal("0"))
            top_dept = max(dept_days.items(), key=lambda x: x[1])[0] if dept_days else None
            points.append({
                "period_label": label,
                "forecast_date": w_start,
                "expected_leave_days": round(float(expected), 1),
                "scheduled_requests": len(confirmed_ids),
                "confirmed_employee_absences": len(confirmed_ids),
                "pending_requests": len(pending_ids),
                "predicted_additional_absences": round(float(predicted), 1) if predicted is not None else None,
                "confirmed_leave_days": round(float(confirmed_days), 1),
                "department_breakdown": {name: round(float(days), 1) for name, days in dept_days.items()},
                "conflicts_count": 0,
                "peak_risk_level": "NO_DATA" if not confirmed_ids and predicted is None else "LOW",
                "affected_department": top_dept,
            })
        return {
            "period": period,
            "group_by": group_by,
            "has_data": bool(upcoming_rows) or qualified,
            "data": points,
            "status": "FORECAST_AVAILABLE" if qualified else ("OBSERVED_ONLY" if upcoming_rows else "INSUFFICIENT_DATA"),
            "historical_request_count": hist_count,
            "data_coverage": {
                "historical_requests": hist_count,
                "months_with_history": len(hist_rows),
                "years_with_history": max((int(row[2] or 0) for row in hist_rows), default=0),
            },
            "prediction_uncertainty": "Historical monthly mean; uncalibrated" if qualified else None,
            "methodology": "Confirmed approved leave and separate pending requests; historical monthly mean only with at least 12 requests across multiple years.",
            "last_updated": datetime.now(timezone.utc).isoformat(),
        }

    async def get_trends_and_analytics(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        employee_id: Optional[uuid.UUID] = None,
        leave_type: Optional[str] = None,
        leave_status: str = "APPROVED",
        group_by: str = "monthly",
        location: Optional[str] = None,
        reporting_manager_id: Optional[uuid.UUID] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Aggregate actual leave duration within tenant and caller scope."""
        cid = self._require_company_id(company_id)
        if group_by not in ("daily", "weekly", "monthly", "quarterly", "yearly"):
            raise BadRequestException(message="Invalid trend grouping.")
        if leave_status not in ("APPROVED", "PENDING", "REJECTED", "CANCELLED"):
            raise BadRequestException(message="Invalid leave status filter.")
        if start_date and end_date and end_date < start_date:
            raise BadRequestException(message="End date must follow start date.")
        if self._empty_scope(allowed_employee_ids):
            return (
                {"period": group_by.title(), "has_data": False, "data": []},
                {
                    "overall_availability_rate": None,
                    "peak_months": [],
                    "avg_duration_days": None,
                    "average_approval_time_hours": None,
                    "type_distribution": [],
                },
            )

        filters = [
            Employee.company_id == cid,
            Employee.is_deleted == False,  # noqa: E712
        ]
        if allowed_employee_ids is not None:
            filters.append(Employee.id.in_(list(allowed_employee_ids)))
        if department_id is not None:
            filters.append(Employee.department_id == department_id)
        if location is not None:
            filters.append(Employee.work_location == location)
        if reporting_manager_id is not None:
            filters.append(or_(Employee.reporting_manager_id == reporting_manager_id,
                               Employee.manager_id == reporting_manager_id))
        if employee_id is not None:
            filters.append(Employee.id == employee_id)
        if leave_type is not None:
            filters.append(LeaveRequest.leave_type == leave_type)
        filters.append(LeaveRequest.status == leave_status)

        since = start_date or date.today() - timedelta(days=365)
        until = end_date or date.today()
        bucket = func.date_trunc({"daily": "day", "weekly": "week", "monthly": "month",
                                  "quarterly": "quarter", "yearly": "year"}[group_by], LeaveRequest.start_date)
        ym_rows = (
            await self.session.execute(
                select(
                    bucket.label("bucket"),
                    func.count(LeaveRequest.id),
                    func.coalesce(func.sum(LeaveRequest.total_days), Decimal("0.0")),
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(and_(*filters, LeaveRequest.start_date >= since, LeaveRequest.start_date <= until))
                .group_by(bucket)
                .order_by(bucket.asc())
            )
        ).fetchall()

        trend_items = [
            {
                "label": r.bucket.date().isoformat() if isinstance(r.bucket, datetime) else str(r.bucket),
                "leave_count": int(r[1] or 0),
                "days_sum": round(float(r[2] or 0.0), 1),
            }
            for r in ym_rows
            if r.bucket
        ]

        month_totals: Dict[str, float] = {}
        for r in ym_rows:
            if r.bucket:
                m_name = r.bucket.strftime("%B")
                month_totals[m_name] = month_totals.get(m_name, 0.0) + float(r[2] or 0.0)
        peak_months = [m for m, _ in sorted(month_totals.items(), key=lambda x: x[1], reverse=True)[:3]]

        summary_row = (
            await self.session.execute(
                select(
                    func.avg(LeaveRequest.total_days),
                    func.avg(
                        case(
                            (
                                and_(
                                    LeaveRequest.reviewed_at.is_not(None),
                                    LeaveRequest.reviewed_at >= LeaveRequest.created_at,
                                ),
                                extract("epoch", LeaveRequest.reviewed_at - LeaveRequest.created_at) / 3600.0,
                            ),
                            else_=None,
                        )
                    ),
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(and_(*filters, LeaveRequest.start_date >= since, LeaveRequest.start_date <= until))
            )
        ).first()

        avg_duration = _safe_round(summary_row[0] if summary_row else None, 1)
        avg_approval_hrs = _safe_round(summary_row[1] if summary_row else None, 1)

        kpis = await self.get_dashboard_kpis(
            cid, allowed_employee_ids=allowed_employee_ids, department_id=department_id
        )
        dist = await self.get_leave_distribution(
            cid, allowed_employee_ids=allowed_employee_ids, department_id=department_id,
            start_date=since, end_date=until, employee_id=employee_id,
            leave_type=leave_type, leave_status=leave_status,
            location=location, reporting_manager_id=reporting_manager_id,
        )

        trends_payload = {
            "period": group_by.title(),
            "has_data": len(trend_items) > 0,
            "data": trend_items,
        }
        analytics_payload = {
            "overall_availability_rate": kpis["team_availability_percentage"],
            "peak_months": peak_months,
            "avg_duration_days": avg_duration,
            "average_approval_time_hours": avg_approval_hrs,
            "type_distribution": dist,
        }
        return trends_payload, analytics_payload

    async def get_chat_history(
        self,
        company_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        limit: int = 20,
        page: int = 1,
    ) -> Dict[str, Any]:
        """Retrieve persisted AI Leave Assistant conversation history scoped strictly to company_id and user_id."""
        cid = self._require_company_id(company_id)
        base_filter = and_(
            AIInteraction.company_id == cid,
            AIInteraction.user_id == user_id,
            AIInteraction.module == "leave_assistant",
        )
        total = int((await self.session.execute(select(func.count(AIInteraction.id)).where(base_filter))).scalar() or 0)
        rows = (
            await self.session.execute(
                select(AIInteraction)
                .where(base_filter)
                .order_by(AIInteraction.created_at.desc())
                .offset((page - 1) * limit)
                .limit(limit)
            )
        ).scalars().all()
        return {
            "total": total,
            "page": page,
            "limit": limit,
            "items": [
                {
                    "id": str(r.id),
                    "prompt": r.prompt,
                    "response": r.response,
                    "model_name": r.model_name,
                    "tokens_used": int(r.tokens_used or 0),
                    "created_at": r.created_at.isoformat() if r.created_at else "",
                }
                for r in rows
            ],
        }
