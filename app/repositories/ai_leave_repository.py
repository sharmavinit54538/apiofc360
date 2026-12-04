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

        if company_policies:
            for cp in company_policies:
                ltype = normalize_leave_type(cp.get("leave_type") or cp.get("name") or "")
                if not ltype or ltype in by_type:
                    continue
                alloc = float(cp.get("days_allowed") or 0.0)
                pend = pending_map.get(ltype, 0.0)
                rem = max(0.0, alloc - pend)
                by_type[ltype] = {
                    "leave_type": ltype,
                    "allocated_days": round(alloc, 1),
                    "carried_forward_days": 0.0,
                    "used_days": 0.0,
                    "pending_days": round(pend, 1),
                    "remaining_days": round(rem, 1),
                    "carry_forward": False,
                    "configured_in_db": True,
                    "_policy_overrides": {},
                }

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

        avail_pct: Optional[float] = None
        if total_employees > 0:
            avail_cnt = max(0, total_employees - today_on_leave)
            avail_pct = round((avail_cnt / total_employees) * 100.0, 1)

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
            "approval_suggestions_count": pending_cnt,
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
    ) -> Dict[str, Any]:
        """Compute real department and shift availability from active employees and approved leaves today."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return {
                "total_employees": 0,
                "available_count": 0,
                "on_leave_count": 0,
                "availability_percentage": None,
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
                select(Employee.id, Employee.department, Employee.shift).where(and_(*emp_filters))
            )
        ).fetchall()

        total_emp = len(emp_rows)
        if total_emp == 0:
            return {
                "total_employees": 0,
                "available_count": 0,
                "on_leave_count": 0,
                "availability_percentage": None,
                "department_breakdown": [],
                "shift_breakdown": [],
            }

        today = date.today()
        on_leave_ids = set(
            (
                await self.session.execute(
                    select(func.distinct(LeaveRequest.employee_id))
                    .select_from(LeaveRequest)
                    .join(Employee, LeaveRequest.employee_id == Employee.id)
                    .where(
                        and_(
                            *emp_filters,
                            func.upper(LeaveRequest.status) == "APPROVED",
                            LeaveRequest.start_date <= today,
                            LeaveRequest.end_date >= today,
                        )
                    )
                )
            )
            .scalars()
            .all()
        )

        # Also map active effective-dated shift assignments where Employee.shift is null
        emp_ids = [r.id for r in emp_rows]
        shift_map: Dict[uuid.UUID, str] = {}
        assign_rows = (
            await self.session.execute(
                select(EmployeeShiftAssignment.employee_id, Shift.name)
                .select_from(EmployeeShiftAssignment)
                .join(Shift, EmployeeShiftAssignment.shift_id == Shift.id)
                .where(
                    and_(
                        EmployeeShiftAssignment.company_id == cid,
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
        for eid, sname in assign_rows:
            if eid not in shift_map and sname:
                shift_map[eid] = str(sname).strip()

        dept_stats: Dict[str, List[int]] = {}
        shift_stats: Dict[str, List[int]] = {}
        for eid, dept, emp_shift in emp_rows:
            dname = (str(dept).strip() if dept else "") or "General"
            is_away = 1 if eid in on_leave_ids else 0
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

        on_leave_count = len(on_leave_ids)
        avail_count = max(0, total_emp - on_leave_count)
        return {
            "total_employees": total_emp,
            "available_count": avail_count,
            "on_leave_count": on_leave_count,
            "availability_percentage": round((avail_count / total_emp) * 100.0, 1),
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
        """Fetch real pending leave requests with batch-computed balances, team overlap, and transparent recommendations."""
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
                    LeaveRequest.reason,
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

        # Fetch company-wide active leave dates & department headcount for real availability math
        dept_counts_rows = (
            await self.session.execute(
                select(
                    Employee.department,
                    func.count(Employee.id),
                )
                .where(and_(Employee.company_id == cid, Employee.is_deleted == False, Employee.status.ilike("ACTIVE")))  # noqa: E712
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
                        Employee.company_id == cid,
                        Employee.is_deleted == False,  # noqa: E712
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
                rem_days = round(max(0.0, float(ep.total_days or 0) - float(ep.used_days or 0)), 1)
            elif lb is not None:
                rem_days = round(float(lb.remaining_days), 1)
            elif cp is not None:
                rem_days = round(float(cp.get("days_allowed") or 0), 1)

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
                rec = "MANUAL_REVIEW"
                conf = 60.0
                reasons.append("No configured leave balance record found for this leave type.")
            elif rem_days < req_days and not rules["settings"]["allow_negative_balance"]:
                rec = "REJECT"
                conf = 92.0
                reasons.append(f"Insufficient balance ({rem_days:.1f} days remaining for {req_days:.1f} requested days).")
            elif overlapping_colleagues or mgr_away or absent_pct > max_absent_pct:
                rec = "DISCUSS"
                conf = 78.0
                if overlapping_colleagues:
                    reasons.append(f"{len(overlapping_colleagues)} colleague(s) in {dept_name} overlap these dates.")
                if mgr_away:
                    reasons.append("Reporting manager is also scheduled on leave during this period.")
                if absent_pct > max_absent_pct:
                    reasons.append(f"Department absence ({absent_pct:.1f}%) exceeds policy limit ({max_absent_pct:.0f}%).")
            else:
                rec = "APPROVE"
                conf = 94.0
                reasons.append(f"Sufficient balance ({rem_days:.1f} days available) and no team coverage conflicts.")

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
                "recommendation": rec,
                "confidence_score": conf,
                "reason": " ".join(reasons),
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
    ) -> Dict[str, Any]:
        """Forecast upcoming leave volume from actual scheduled requests and historical monthly averages."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return {"period": f"Next {weeks_ahead} Weeks", "group_by": group_by, "has_data": False, "data": []}

        today = date.today()
        horizon_end = today + timedelta(days=weeks_ahead * 7 - 1)
        emp_filters = self._emp_filters(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
        )

        # 1. Actual upcoming APPROVED/PENDING leave requests
        upcoming_rows = (
            await self.session.execute(
                select(
                    LeaveRequest.start_date,
                    LeaveRequest.end_date,
                    LeaveRequest.total_days,
                    LeaveRequest.status,
                    Employee.department,
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(
                    and_(
                        *emp_filters,
                        func.upper(LeaveRequest.status).in_(("APPROVED", "PENDING")),
                        LeaveRequest.start_date <= horizon_end,
                        LeaveRequest.end_date >= today,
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
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(
                    and_(
                        *emp_filters,
                        func.upper(LeaveRequest.status) == "APPROVED",
                        LeaveRequest.start_date < today,
                    )
                )
                .group_by(extract("month", LeaveRequest.start_date))
            )
        ).fetchall()
        hist_month_weekly_avg: Dict[int, float] = {}
        for m_raw, sum_days, yr_cnt in hist_rows:
            if m_raw:
                yrs = max(1, int(yr_cnt or 1))
                hist_month_weekly_avg[int(m_raw)] = (float(sum_days or 0.0) / yrs) / 4.33

        if not upcoming_rows and not hist_month_weekly_avg:
            return {"period": f"Next {weeks_ahead} Weeks", "group_by": group_by, "has_data": False, "data": []}

        points: List[Dict[str, Any]] = []
        for idx in range(weeks_ahead):
            w_start = today + timedelta(days=idx * 7)
            w_end = w_start + timedelta(days=6)
            label = f"W{idx + 1} ({w_start.strftime('%b %d')})"

            sched_days = 0.0
            req_cnt = 0
            dept_days: Dict[str, float] = {}
            for r in upcoming_rows:
                if _dates_overlap(w_start, w_end, r.start_date, r.end_date):
                    ov_days = float((min(w_end, r.end_date) - max(w_start, r.start_date)).days + 1)
                    sched_days += ov_days
                    req_cnt += 1
                    dname = (str(r.department or "General").strip() or "General")
                    dept_days[dname] = dept_days.get(dname, 0.0) + ov_days

            expected = sched_days if sched_days > 0 else round(hist_month_weekly_avg.get(w_start.month, 0.0), 1)
            top_dept = max(dept_days.items(), key=lambda x: x[1])[0] if dept_days else None
            risk = "HIGH" if expected >= 10 else ("MEDIUM" if expected >= 4 else "LOW")

            points.append({
                "period_label": label,
                "expected_leave_days": round(expected, 1),
                "scheduled_requests": req_cnt,
                "conflicts_count": max(0, req_cnt - 1) if req_cnt > 1 and top_dept else 0,
                "peak_risk_level": risk if (req_cnt > 0 or expected > 0) else "NO_DATA",
                "affected_department": top_dept,
            })

        return {
            "period": f"Next {weeks_ahead} Weeks",
            "group_by": group_by,
            "has_data": True,
            "data": points,
        }

    async def get_trends_and_analytics(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Compute real monthly leave trends, peak months, average duration, and availability rate."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return (
                {"period": "Monthly", "has_data": False, "data": []},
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

        since = date.today() - timedelta(days=365)
        ym_rows = (
            await self.session.execute(
                select(
                    extract("year", LeaveRequest.start_date).label("y"),
                    extract("month", LeaveRequest.start_date).label("m"),
                    func.count(LeaveRequest.id),
                    func.coalesce(func.sum(LeaveRequest.total_days), Decimal("0.0")),
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(and_(*filters, LeaveRequest.start_date >= since))
                .group_by(extract("year", LeaveRequest.start_date), extract("month", LeaveRequest.start_date))
                .order_by(extract("year", LeaveRequest.start_date).asc(), extract("month", LeaveRequest.start_date).asc())
            )
        ).fetchall()

        trend_items = [
            {
                "label": date(int(r.y), int(r.m), 1).strftime("%b %Y"),
                "leave_count": int(r[2] or 0),
                "days_sum": round(float(r[3] or 0.0), 1),
            }
            for r in ym_rows
            if r.y and r.m
        ]

        month_totals: Dict[str, float] = {}
        for r in ym_rows:
            if r.m:
                m_name = date(2026, int(r.m), 1).strftime("%B")
                month_totals[m_name] = month_totals.get(m_name, 0.0) + float(r[3] or 0.0)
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
                .where(and_(*filters))
            )
        ).first()

        avg_duration = _safe_round(summary_row[0] if summary_row else None, 1)
        avg_approval_hrs = _safe_round(summary_row[1] if summary_row else None, 1)

        kpis = await self.get_dashboard_kpis(
            cid, allowed_employee_ids=allowed_employee_ids, department_id=department_id
        )
        dist = await self.get_leave_distribution(
            cid, allowed_employee_ids=allowed_employee_ids, department_id=department_id
        )

        trends_payload = {
            "period": "Monthly",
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
