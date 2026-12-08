"""Hardened Roster Service - lifecycle workflows, conflict detection, concurrency, revisions, and bulk CSV import."""

from __future__ import annotations

import csv
import io
import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Tuple

from fastapi import UploadFile
from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.models.attendance import Attendance
from app.attendance.services.roster_compliance_service import (
    RosterComplianceEngine,
    enqueue_roster_notification,
    evaluate_employee_eligibility,
    evaluate_weekly_off_schedule,
    get_effective_roster_policy,
    load_active_exit_map,
    preload_roster_policies,
    record_roster_audit,
    select_policy_for_employee,
)
from app.attendance.services.roster_rbac import assert_manager_team_scope, canonical_roster_role
from app.attendance.services.validation_service import (
    assert_attendance_period_editable,
    attendance_period_block_reason,
    get_payroll_period_for_attendance_date,
)
from app.attendance.utils.time_parse import InvalidTimeFormatError, parse_time_str
from app.attendance.utils.timezone import company_today, get_company_tz, get_employee_tz
from app.core.cache_layer import invalidate_shifts_cache
from app.core.exceptions import AppException
from app.middleware.request_id import get_current_correlation_id, get_current_request_id
from app.models.audit_log import create_audit_entry
from app.models.calendar.holiday import HolidayCalendar
from app.models.core_modules import Holiday
from app.models.employee import Employee
from app.models.leave import LeaveRequest
from app.models.onboarding import CompanySettings
from app.models.roster_domain import EmployeeWeeklyOffSchedule, ShiftSwapRequest
from app.models.shift import EmployeeShiftAssignment, Shift, ShiftChangeRequest, ShiftVersion
from app.models.shift_plan import (
    EntryApprovalStatus,
    ShiftPlan,
    ShiftPlanEntry,
    ShiftPlanRevision,
    ShiftPlanSource,
    ShiftPlanStatus,
    ShiftType,
)
from app.models.user.role import RoleEnum
from app.services.calendar_service import _is_holiday_applicable_to_employee, project_holiday_date

logger = logging.getLogger(__name__)

MAX_ROSTER_BULK_ROWS = 2000
MAX_ROSTER_CSV_BYTES = 5 * 1024 * 1024  # 5 MB

_OFF_SHIFT_TYPES = {
    ShiftType.OFF,
    ShiftType.WEEKLY_OFF,
    ShiftType.HOLIDAY,
    ShiftType.LEAVE,
}
_DEFAULT_WORKING_DAYS = {"Mon", "Tue", "Wed", "Thu", "Fri"}
_WEEKDAY_MAP = {
    "mon": "Mon", "monday": "Mon",
    "tue": "Tue", "tuesday": "Tue",
    "wed": "Wed", "wednesday": "Wed",
    "thu": "Thu", "thursday": "Thu",
    "fri": "Fri", "friday": "Fri",
    "sat": "Sat", "saturday": "Sat",
    "sun": "Sun", "sunday": "Sun",
}

_HARD_CONFLICT_CODES = {
    "DUPLICATE_ROSTER_ENTRY",
    "INTRA_DAY_TIME_OVERLAP",
    "SPLIT_SHIFT_NOT_ALLOWED",
    "SPLIT_SHIFT_GAP_TOO_SMALL",
    "OVERNIGHT_OVERLAP_CONFLICT",
    "ATTENDANCE_PERIOD_LOCKED",
    "HISTORICAL_ATTENDANCE_LOCKED",
    "INELIGIBLE_EMPLOYEE",
    "PLAN_LOCKED",
}


def _to_time_or_none(val: Any) -> Optional[time]:
    if val is None or val == "":
        return None
    if isinstance(val, time):
        return val
    return parse_time_str(val)


def _format_time_or_none(val: Any) -> Optional[str]:
    t = _to_time_or_none(val)
    return t.strftime("%H:%M") if t else None


def _normalize_working_days(raw: Any) -> set[str]:
    if not raw:
        return set(_DEFAULT_WORKING_DAYS)
    result: set[str] = set()
    items: Iterable[Any] = ()
    if isinstance(raw, dict):
        items = [k for k, v in raw.items() if v]
    elif isinstance(raw, (list, tuple, set)):
        items = raw
    for item in items:
        clean = str(item).strip().lower()
        if clean in _WEEKDAY_MAP:
            result.add(_WEEKDAY_MAP[clean])
        elif len(clean) >= 3 and clean[:3] in _WEEKDAY_MAP:
            result.add(_WEEKDAY_MAP[clean[:3]])
    return result or set(_DEFAULT_WORKING_DAYS)


def _parse_shift_type_strict(val: Optional[str]) -> Optional[ShiftType]:
    if val is None or not str(val).strip():
        return None
    norm = str(val).strip().upper().replace(" ", "_").replace("-", "_")
    try:
        return ShiftType(norm)
    except ValueError as exc:
        raise AppException(
            message=f"Unsupported shift_type '{val}'. Allowed: {[t.value for t in ShiftType]}.",
            status_code=400,
        ) from exc


def _calc_working_hours(start_t: Optional[time], end_t: Optional[time], break_mins: int = 0) -> Optional[float]:
    if start_t is None or end_t is None:
        return None
    s_min = start_t.hour * 60 + start_t.minute
    e_min = end_t.hour * 60 + end_t.minute
    if e_min <= s_min:
        e_min += 24 * 60
    net_min = max(0, (e_min - s_min) - max(0, break_mins))
    return round(net_min / 60.0, 2)


def _intervals_overlap_same_day(s1: time, e1: time, s2: time, e2: time) -> bool:
    s1_m = s1.hour * 60 + s1.minute
    e1_m = e1.hour * 60 + e1.minute
    if e1_m <= s1_m:
        e1_m += 1440
    s2_m = s2.hour * 60 + s2.minute
    e2_m = e2.hour * 60 + e2.minute
    if e2_m <= s2_m:
        e2_m += 1440
    return (s1_m < e2_m) and (s2_m < e1_m)


class RosterService:
    """Enterprise roster service with strict lifecycle, validation, and N+1-free queries."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # ─────────────────────────────────────────────────────────────────────────
    # Plans & Lifecycle Transitions (DRAFT -> PUBLISHED -> ARCHIVED)
    # ─────────────────────────────────────────────────────────────────────────

    async def create_plan(
        self,
        company_id: uuid.UUID,
        created_by: uuid.UUID,
        *,
        name: Optional[str],
        department: Optional[str],
        plan_type: str,
        period_start: date,
        period_end: date,
        allow_split_shifts: bool = False,
    ) -> ShiftPlan:
        if period_end < period_start:
            raise AppException(message="period_end must be >= period_start.", status_code=400)

        plan = ShiftPlan(
            company_id=company_id,
            department=department.strip() if department else None,
            plan_type=plan_type,
            period_start=period_start,
            period_end=period_end,
            source=ShiftPlanSource.MANUAL,
            status=ShiftPlanStatus.DRAFT,
            version=1,
            allow_split_shifts=allow_split_shifts,
            ai_optimization_notes=name.strip() if name and name.strip() else None,
            created_by=created_by,
            updated_by=created_by,
        )
        self.db.add(plan)
        await self.db.flush()
        await self._add_revision_async(
            company_id=company_id,
            plan_id=plan.id,
            action="PLAN_CREATED",
            actor_id=created_by,
            new_state={
                "status": ShiftPlanStatus.DRAFT.value,
                "period_start": period_start.isoformat(),
                "period_end": period_end.isoformat(),
                "allow_split_shifts": allow_split_shifts,
            },
        )
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=created_by,
            entity_type="shift_plan",
            entity_id=str(plan.id),
            action="PLAN_CREATED",
            new_values={"period_start": period_start.isoformat(), "period_end": period_end.isoformat()},
        )
        await self.db.commit()
        await self.db.refresh(plan)
        return plan

    async def list_plans(
        self,
        company_id: uuid.UUID,
        *,
        status_filter: Optional[str] = None,
        page: int = 1,
        limit: int = 20,
    ) -> Tuple[List[Dict[str, Any]], int]:
        stmt = select(ShiftPlan).where(ShiftPlan.company_id == company_id)
        if status_filter:
            stmt = stmt.where(cast(ShiftPlan.status, String) == status_filter.upper())
        total = (await self.db.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
        plans = list(
            (
                await self.db.execute(
                    stmt.order_by(ShiftPlan.period_start.desc(), ShiftPlan.created_at.desc())
                    .offset((page - 1) * limit)
                    .limit(limit)
                )
            ).scalars().all()
        )
        counts_map: Dict[uuid.UUID, Dict[str, int]] = {}
        if plans:
            pids = [p.id for p in plans]
            agg_rows = (
                await self.db.execute(
                    select(
                        ShiftPlanEntry.plan_id,
                        cast(ShiftPlanEntry.approval_status, String),
                        func.count(ShiftPlanEntry.id),
                    )
                    .where(ShiftPlanEntry.plan_id.in_(pids), ShiftPlanEntry.company_id == company_id)
                    .group_by(ShiftPlanEntry.plan_id, cast(ShiftPlanEntry.approval_status, String))
                )
            ).all()
            for pid, app_st, cnt in agg_rows:
                b = counts_map.setdefault(pid, {"total": 0, "approved": 0, "pending": 0, "rejected": 0})
                c = int(cnt or 0)
                b["total"] += c
                if app_st == EntryApprovalStatus.APPROVED.value:
                    b["approved"] += c
                elif app_st == EntryApprovalStatus.PENDING.value:
                    b["pending"] += c
                elif app_st == EntryApprovalStatus.REJECTED.value:
                    b["rejected"] += c

        return [self._serialize_plan(p, counts_map.get(p.id)) for p in plans], int(total)

    async def get_plan(self, plan_id: uuid.UUID, company_id: uuid.UUID) -> Dict[str, Any]:
        plan = (
            await self.db.execute(
                select(ShiftPlan).where(ShiftPlan.id == plan_id, ShiftPlan.company_id == company_id)
            )
        ).scalars().first()
        if not plan:
            raise AppException(message="Roster plan not found.", status_code=404)
        agg_rows = (
            await self.db.execute(
                select(cast(ShiftPlanEntry.approval_status, String), func.count(ShiftPlanEntry.id))
                .where(ShiftPlanEntry.plan_id == plan.id, ShiftPlanEntry.company_id == company_id)
                .group_by(cast(ShiftPlanEntry.approval_status, String))
            )
        ).all()
        stats = {"total": 0, "approved": 0, "pending": 0, "rejected": 0}
        for app_st, cnt in agg_rows:
            c = int(cnt or 0)
            stats["total"] += c
            if app_st == EntryApprovalStatus.APPROVED.value:
                stats["approved"] += c
            elif app_st == EntryApprovalStatus.PENDING.value:
                stats["pending"] += c
            elif app_st == EntryApprovalStatus.REJECTED.value:
                stats["rejected"] += c
        return self._serialize_plan(plan, stats)

    async def publish_plan(
        self,
        plan_id: uuid.UUID,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        expected_version: Optional[int] = None,
        auto_approve_pending: bool = False,
        notify_employees: bool = True,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        plan = (
            await self.db.execute(
                select(ShiftPlan)
                .where(ShiftPlan.id == plan_id, ShiftPlan.company_id == company_id)
                .with_for_update()
            )
        ).scalars().first()
        if not plan:
            raise AppException(message="Roster plan not found.", status_code=404)
        if expected_version is not None and int(plan.version or 1) != expected_version:
            raise AppException(
                message=f"Stale plan version (expected {expected_version}, current {plan.version}). Reload and retry.",
                status_code=409,
            )
        if plan.status in (ShiftPlanStatus.ARCHIVED, ShiftPlanStatus.LOCKED):
            raise AppException(message=f"Plan in status {plan.status.value} cannot be published directly.", status_code=409)

        entries = list(
            (
                await self.db.execute(
                    select(ShiftPlanEntry)
                    .where(
                        ShiftPlanEntry.plan_id == plan.id,
                        ShiftPlanEntry.company_id == company_id,
                        ShiftPlanEntry.cancelled_at.is_(None),
                    )
                    .order_by(ShiftPlanEntry.employee_id.asc(), ShiftPlanEntry.shift_date.asc(), ShiftPlanEntry.split_index.asc())
                    .with_for_update()
                )
            ).scalars().all()
        )
        if not entries:
            raise AppException(message="Cannot publish an empty roster plan.", status_code=400)

        target_entries = [
            e
            for e in entries
            if e.approval_status == EntryApprovalStatus.APPROVED
            or (auto_approve_pending and e.approval_status == EntryApprovalStatus.PENDING)
        ]
        if not target_entries:
            raise AppException(
                message="Plan has no APPROVED entries to publish (approve entries first or pass auto_approve_pending=true).",
                status_code=409,
            )

        # Lock target employees deterministically & pre-check conflicts/staffing/compliance
        emp_ids = sorted({e.employee_id for e in target_entries})
        if emp_ids:
            await self.db.execute(
                select(Employee.id)
                .where(Employee.company_id == company_id, Employee.id.in_(emp_ids))
                .order_by(Employee.id.asc())
                .with_for_update()
            )
        dates = [e.shift_date for e in target_entries]
        ctx = await self._load_validation_context(company_id, emp_ids, min(dates), max(dates))
        org_policy = await get_effective_roster_policy(
            self.db, company_id, branch_id=getattr(plan, "branch_id", None), department_id=getattr(plan, "department_id", None)
        )

        # R30 Staffing evaluation on publish
        staffing_report = await RosterComplianceEngine(self.db).evaluate_staffing_requirements(
            company_id,
            start_date=plan.period_start,
            end_date=plan.period_end,
            plan_id=plan.id,
            extra_entries=target_entries,
        )
        plan.validation_report = staffing_report
        if org_policy.enforce_min_staffing_on_publish and staffing_report.get("blocking_breaches", 0) > 0:
            raise AppException(
                message=f"Publish blocked by {staffing_report['blocking_breaches']} staffing requirement breach(es).",
                status_code=409,
                errors=staffing_report.get("breaches"),
            )

        comp_tz = await get_company_tz(self.db, str(company_id))
        published_user_ids: set[uuid.UUID] = set()
        now = datetime.now(timezone.utc)
        for entry in target_entries:
            emp = ctx["employees"].get(entry.employee_id)
            if not emp:
                raise AppException(
                    message=f"Employee {entry.employee_id} is inactive or deleted; remove entry before publishing.",
                    status_code=409,
                )
            st_val = entry.shift_type.value if isinstance(entry.shift_type, ShiftType) else str(entry.shift_type)
            conflicts = await self._detect_entry_conflicts(
                company_id=company_id,
                emp=emp,
                shift_date=entry.shift_date,
                shift_id=entry.shift_id,
                shift_type_val=st_val,
                start_t=entry.start_time,
                end_t=entry.end_time,
                exclude_entry_id=entry.id,
                plan=plan,
                ctx=ctx,
            )
            blocking = [
                c for c in conflicts
                if c["code"] in _HARD_CONFLICT_CODES or not entry.is_override
            ]
            if blocking:
                raise AppException(
                    message=f"Cannot publish plan due to conflict on {entry.shift_date.isoformat()} for {emp.first_name} {emp.last_name}: {blocking[0]['message']}",
                    status_code=409,
                )

            if entry.approval_status == EntryApprovalStatus.PENDING and auto_approve_pending:
                entry.approval_status = EntryApprovalStatus.APPROVED
                entry.approved_by = actor_id
                entry.approved_at = now
            # Capture immutable shift snapshot on entry before publishing (R08, R20, R21)
            sh_obj = ctx["shifts_by_id"].get(entry.shift_id) if entry.shift_id else None
            emp_tz = await get_employee_tz(self.db, emp, fallback_company_tz=comp_tz)
            self._apply_entry_snapshot_metadata(entry, sh_obj, emp_tz, ctx["versions_by_shift"].get(entry.shift_id, []) if entry.shift_id else [])
            entry.is_published_active = True
            entry.updated_by = actor_id
            entry.updated_at = now
            if emp.user_id:
                published_user_ids.add(emp.user_id)

        old_status = plan.status.value if isinstance(plan.status, ShiftPlanStatus) else str(plan.status)
        plan.status = ShiftPlanStatus.PUBLISHED
        plan.published_by = actor_id
        plan.published_at = now
        plan.published_snapshot_json = {
            "published_at": now.isoformat(),
            "published_by": str(actor_id),
            "entry_count": len(target_entries),
            "entries": [self._entry_snapshot(e) for e in target_entries[:500]],
        }
        plan.version = int(plan.version or 1) + 1
        plan.updated_by = actor_id
        plan.updated_at = now

        await self._add_revision_async(
            company_id=company_id,
            plan_id=plan.id,
            action="PLAN_PUBLISHED",
            actor_id=actor_id,
            approval_by=actor_id,
            approved_at=now,
            affected_employee_ids=[str(eid) for eid in emp_ids],
            reason=reason,
            previous_state={"status": old_status},
            new_state={"status": ShiftPlanStatus.PUBLISHED.value, "activated_entries": len(target_entries)},
        )
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=actor_id,
            entity_type="shift_plan",
            entity_id=str(plan.id),
            action="PLAN_PUBLISHED",
            previous_values={"status": old_status},
            new_values={"status": ShiftPlanStatus.PUBLISHED.value, "activated_entries": len(target_entries)},
            reason=reason,
        )
        self.db.add(
            create_audit_entry(
                action="ROSTER_PLAN_PUBLISHED",
                company_id=company_id,
                user_id=actor_id,
                entity_type="shift_plan",
                entity_id=str(plan.id),
                details=f"Published roster plan {plan.id} with {len(target_entries)} active entry/entries",
            )
        )
        if notify_employees and published_user_ids:
            await self._notify_roster_users(
                company_id=company_id,
                recipient_ids=list(published_user_ids),
                actor_id=actor_id,
                notif_type="ROSTER_PUBLISHED",
                title="Work Roster Published",
                body=f"Your work schedule for {plan.period_start.isoformat()} to {plan.period_end.isoformat()} has been published.",
                dedupe_key=f"plan_pub:{plan.id}:v{plan.version}",
                entity_type="shift_plan",
                entity_id=str(plan.id),
            )

        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise AppException(
                message="Authoritative published schedule already exists for one or more employee dates.",
                status_code=409,
            ) from exc
        await self.db.refresh(plan)
        await self._invalidate_cache_safe(company_id)
        return await self.get_plan(plan.id, company_id)

    async def submit_plan(
        self,
        plan_id: uuid.UUID,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        expected_version: Optional[int] = None,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        plan = await self._lock_plan(plan_id, company_id, expected_version=expected_version)
        if plan.status not in (ShiftPlanStatus.DRAFT, ShiftPlanStatus.REVISED):
            raise AppException(message=f"Only DRAFT or REVISED plans can be submitted (current: {plan.status.value}).", status_code=409)
        old_st = plan.status.value
        now = datetime.now(timezone.utc)
        plan.status = ShiftPlanStatus.SUBMITTED
        plan.submitted_by = actor_id
        plan.submitted_at = now
        plan.version = int(plan.version or 1) + 1
        plan.updated_by = actor_id
        plan.updated_at = now
        await self._add_revision_async(
            company_id=company_id, plan_id=plan.id, action="PLAN_SUBMITTED", actor_id=actor_id, reason=reason,
            previous_state={"status": old_st}, new_state={"status": ShiftPlanStatus.SUBMITTED.value},
        )
        record_roster_audit(self.db, company_id=company_id, actor_id=actor_id, entity_type="shift_plan", entity_id=str(plan.id), action="PLAN_SUBMITTED", reason=reason)
        await self.db.commit()
        return await self.get_plan(plan.id, company_id)

    async def approve_plan(
        self,
        plan_id: uuid.UUID,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        expected_version: Optional[int] = None,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        plan = await self._lock_plan(plan_id, company_id, expected_version=expected_version)
        if plan.status not in (ShiftPlanStatus.DRAFT, ShiftPlanStatus.SUBMITTED, ShiftPlanStatus.REVISED):
            raise AppException(message=f"Plan in status {plan.status.value} cannot be approved.", status_code=409)
        old_st = plan.status.value
        now = datetime.now(timezone.utc)
        plan.status = ShiftPlanStatus.APPROVED
        plan.approved_by = actor_id
        plan.approved_at = now
        plan.version = int(plan.version or 1) + 1
        plan.updated_by = actor_id
        plan.updated_at = now
        await self._add_revision_async(
            company_id=company_id, plan_id=plan.id, action="PLAN_APPROVED", actor_id=actor_id, approval_by=actor_id, approved_at=now,
            reason=reason, previous_state={"status": old_st}, new_state={"status": ShiftPlanStatus.APPROVED.value},
        )
        record_roster_audit(self.db, company_id=company_id, actor_id=actor_id, entity_type="shift_plan", entity_id=str(plan.id), action="PLAN_APPROVED", reason=reason)
        await self.db.commit()
        return await self.get_plan(plan.id, company_id)

    async def reject_plan(
        self,
        plan_id: uuid.UUID,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        reason: str,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not (reason and reason.strip()):
            raise AppException(message="Rejection reason is required.", status_code=400)
        plan = await self._lock_plan(plan_id, company_id, expected_version=expected_version)
        if plan.status not in (ShiftPlanStatus.SUBMITTED, ShiftPlanStatus.APPROVED):
            raise AppException(message=f"Plan in status {plan.status.value} cannot be rejected back to DRAFT.", status_code=409)
        old_st = plan.status.value
        now = datetime.now(timezone.utc)
        plan.status = ShiftPlanStatus.DRAFT
        plan.rejected_by = actor_id
        plan.rejected_at = now
        plan.rejection_reason = reason.strip()
        plan.version = int(plan.version or 1) + 1
        plan.updated_by = actor_id
        plan.updated_at = now
        await self._add_revision_async(
            company_id=company_id, plan_id=plan.id, action="PLAN_REJECTED", actor_id=actor_id, reason=reason.strip(),
            previous_state={"status": old_st}, new_state={"status": ShiftPlanStatus.DRAFT.value},
        )
        record_roster_audit(self.db, company_id=company_id, actor_id=actor_id, entity_type="shift_plan", entity_id=str(plan.id), action="PLAN_REJECTED", reason=reason.strip())
        await self.db.commit()
        return await self.get_plan(plan.id, company_id)

    async def lock_plan(
        self,
        plan_id: uuid.UUID,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        reason: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        plan = await self._lock_plan(plan_id, company_id, expected_version=expected_version)
        if plan.status not in (ShiftPlanStatus.PUBLISHED, ShiftPlanStatus.APPROVED, ShiftPlanStatus.REVISED):
            raise AppException(message=f"Only PUBLISHED/APPROVED plans can be locked (current: {plan.status.value}).", status_code=409)
        old_st = plan.status.value
        now = datetime.now(timezone.utc)
        plan.status = ShiftPlanStatus.LOCKED
        plan.locked_by = actor_id
        plan.locked_at = now
        plan.lock_reason = (reason or "Locked after publication").strip()
        plan.version = int(plan.version or 1) + 1
        plan.updated_by = actor_id
        plan.updated_at = now
        await self._add_revision_async(
            company_id=company_id, plan_id=plan.id, action="PLAN_LOCKED", actor_id=actor_id, reason=plan.lock_reason,
            previous_state={"status": old_st}, new_state={"status": ShiftPlanStatus.LOCKED.value},
        )
        record_roster_audit(self.db, company_id=company_id, actor_id=actor_id, entity_type="shift_plan", entity_id=str(plan.id), action="PLAN_LOCKED", reason=plan.lock_reason)
        await self.db.commit()
        return await self.get_plan(plan.id, company_id)

    async def unlock_plan(
        self,
        plan_id: uuid.UUID,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        reason: str,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not (reason and reason.strip()):
            raise AppException(message="Explicit reason is required to unlock a locked roster plan (R20/R32).", status_code=400)
        plan = await self._lock_plan(plan_id, company_id, expected_version=expected_version)
        if plan.status != ShiftPlanStatus.LOCKED:
            raise AppException(message="Only LOCKED plans can be unlocked.", status_code=409)
        now = datetime.now(timezone.utc)
        plan.status = ShiftPlanStatus.PUBLISHED
        plan.unlocked_by = actor_id
        plan.unlocked_at = now
        plan.unlock_reason = reason.strip()
        plan.version = int(plan.version or 1) + 1
        plan.updated_by = actor_id
        plan.updated_at = now
        await self._add_revision_async(
            company_id=company_id, plan_id=plan.id, action="PLAN_UNLOCKED", actor_id=actor_id, reason=reason.strip(),
            previous_state={"status": ShiftPlanStatus.LOCKED.value}, new_state={"status": ShiftPlanStatus.PUBLISHED.value},
        )
        record_roster_audit(self.db, company_id=company_id, actor_id=actor_id, entity_type="shift_plan", entity_id=str(plan.id), action="PLAN_UNLOCKED", reason=reason.strip())
        await self.db.commit()
        return await self.get_plan(plan.id, company_id)

    async def revise_plan(
        self,
        plan_id: uuid.UUID,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        reason: str,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not (reason and reason.strip()):
            raise AppException(message="Revision reason is required to revise a published roster plan (R20).", status_code=400)
        plan = await self._lock_plan(plan_id, company_id, expected_version=expected_version)
        if plan.status != ShiftPlanStatus.PUBLISHED:
            raise AppException(message=f"Only PUBLISHED plans can be transitioned to REVISED (current: {plan.status.value}).", status_code=409)
        now = datetime.now(timezone.utc)
        plan.status = ShiftPlanStatus.REVISED
        plan.version = int(plan.version or 1) + 1
        plan.updated_by = actor_id
        plan.updated_at = now
        await self._add_revision_async(
            company_id=company_id, plan_id=plan.id, action="PLAN_REVISED", actor_id=actor_id, reason=reason.strip(),
            previous_state={"status": ShiftPlanStatus.PUBLISHED.value, "snapshot": plan.published_snapshot_json},
            new_state={"status": ShiftPlanStatus.REVISED.value},
        )
        record_roster_audit(self.db, company_id=company_id, actor_id=actor_id, entity_type="shift_plan", entity_id=str(plan.id), action="PLAN_REVISED", reason=reason.strip())
        await self.db.commit()
        return await self.get_plan(plan.id, company_id)

    async def _lock_plan(
        self, plan_id: uuid.UUID, company_id: uuid.UUID, *, expected_version: Optional[int] = None
    ) -> ShiftPlan:
        plan = (
            await self.db.execute(
                select(ShiftPlan).where(ShiftPlan.id == plan_id, ShiftPlan.company_id == company_id).with_for_update()
            )
        ).scalars().first()
        if not plan:
            raise AppException(message="Roster plan not found.", status_code=404)
        if expected_version is not None and int(plan.version or 1) != expected_version:
            raise AppException(
                message=f"Stale plan version (expected {expected_version}, current {plan.version}). Reload and retry.",
                status_code=409,
            )
        return plan

    async def archive_plan(
        self,
        plan_id: uuid.UUID,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        expected_version: Optional[int] = None,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        plan = (
            await self.db.execute(
                select(ShiftPlan)
                .where(ShiftPlan.id == plan_id, ShiftPlan.company_id == company_id)
                .with_for_update()
            )
        ).scalars().first()
        if not plan:
            raise AppException(message="Roster plan not found.", status_code=404)
        if expected_version is not None and int(plan.version or 1) != expected_version:
            raise AppException(
                message=f"Stale plan version (expected {expected_version}, current {plan.version}).",
                status_code=409,
            )
        if plan.status == ShiftPlanStatus.ARCHIVED:
            raise AppException(message="Plan is already archived.", status_code=409)

        entries = list(
            (
                await self.db.execute(
                    select(ShiftPlanEntry)
                    .where(ShiftPlanEntry.plan_id == plan.id, ShiftPlanEntry.company_id == company_id)
                    .with_for_update()
                )
            ).scalars().all()
        )
        for entry in entries:
            if entry.is_published_active:
                entry.is_published_active = False
                entry.updated_by = actor_id
                entry.updated_at = datetime.now(timezone.utc)

        old_status = plan.status.value if isinstance(plan.status, ShiftPlanStatus) else str(plan.status)
        plan.status = ShiftPlanStatus.ARCHIVED
        plan.archived_by = actor_id
        plan.archived_at = datetime.now(timezone.utc)
        plan.version = int(plan.version or 1) + 1
        plan.updated_by = actor_id
        plan.updated_at = datetime.now(timezone.utc)

        await self._add_revision_async(
            company_id=company_id,
            plan_id=plan.id,
            action="PLAN_ARCHIVED",
            actor_id=actor_id,
            reason=reason,
            previous_state={"status": old_status},
            new_state={"status": ShiftPlanStatus.ARCHIVED.value},
        )
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=actor_id,
            entity_type="shift_plan",
            entity_id=str(plan.id),
            action="PLAN_ARCHIVED",
            previous_values={"status": old_status},
            new_values={"status": ShiftPlanStatus.ARCHIVED.value},
            reason=reason,
        )
        self.db.add(
            create_audit_entry(
                action="ROSTER_PLAN_ARCHIVED",
                company_id=company_id,
                user_id=actor_id,
                entity_type="shift_plan",
                entity_id=str(plan.id),
                details=f"Archived roster plan {plan.id}",
            )
        )
        await self.db.commit()
        await self._invalidate_cache_safe(company_id)
        return await self.get_plan(plan.id, company_id)

    # ─────────────────────────────────────────────────────────────────────────
    # Conflict Validation API Helper
    # ─────────────────────────────────────────────────────────────────────────

    async def validate_single_conflicts(
        self,
        company_id: uuid.UUID,
        *,
        employee_id: uuid.UUID,
        shift_date: date,
        shift_id: Optional[uuid.UUID] = None,
        shift_type: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        exclude_entry_id: Optional[uuid.UUID] = None,
    ) -> Dict[str, Any]:
        emp = (
            await self.db.execute(
                select(Employee).where(
                    Employee.id == employee_id,
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                )
            )
        ).scalars().first()
        if not emp:
            raise AppException(message="Employee not found in this company.", status_code=404)

        shift_obj = await self._load_active_shift(company_id, shift_id) if shift_id else None
        st_enum, s_time, e_time, _ = self._resolve_shift_fields(shift_obj, shift_type, start_time, end_time, None)
        ctx = await self._load_validation_context(company_id, [employee_id], shift_date, shift_date)
        conflicts = await self._detect_entry_conflicts(
            company_id=company_id,
            emp=emp,
            shift_date=shift_date,
            shift_id=shift_id,
            shift_type_val=st_enum.value,
            start_t=s_time,
            end_t=e_time,
            exclude_entry_id=exclude_entry_id,
            plan=None,
            ctx=ctx,
        )
        return {
            "has_conflicts": len(conflicts) > 0,
            "blocking_conflicts": [c for c in conflicts if c["hard_block"]],
            "overridable_conflicts": [c for c in conflicts if not c["hard_block"]],
            "conflicts": conflicts,
        }

    # ─────────────────────────────────────────────────────────────────────────
    # Single Entry CRUD + Approve/Reject
    # ─────────────────────────────────────────────────────────────────────────

    async def create_entry(
        self,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        employee_id: uuid.UUID,
        shift_date: date,
        plan_id: Optional[uuid.UUID] = None,
        shift_id: Optional[uuid.UUID] = None,
        shift_type: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        break_duration_minutes: Optional[int] = None,
        work_location: Optional[str] = None,
        notes: Optional[str] = None,
        override_conflict: bool = False,
        override_reason: Optional[str] = None,
        publish_immediately: bool = False,
        replace_existing: bool = False,
        actor_role: Optional[str] = None,
    ) -> Dict[str, Any]:
        emp = (
            await self.db.execute(
                select(Employee)
                .where(
                    Employee.id == employee_id,
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                    Employee.is_active == True,
                )
                .with_for_update()
            )
        ).scalars().first()
        if not emp:
            raise AppException(message="Active employee not found in this company.", status_code=404)

        shift_obj = await self._load_active_shift(company_id, shift_id) if shift_id else None
        st_enum, s_time, e_time, brk_mins = self._resolve_shift_fields(
            shift_obj, shift_type, start_time, end_time, break_duration_minutes
        )

        if publish_immediately and canonical_roster_role({"role": actor_role}) not in {
            RoleEnum.ORG_OWNER.value,
            RoleEnum.HR_ADMIN.value,
            RoleEnum.IT_ADMIN.value,
        }:
            raise AppException(message="Only administrators may publish roster entries immediately.", status_code=403)

        plan = await self._resolve_target_plan(
            company_id=company_id,
            plan_id=plan_id,
            shift_date=shift_date,
            actor_id=actor_id,
            for_publish=publish_immediately,
        )

        ctx = await self._load_validation_context(company_id, [employee_id], shift_date, shift_date)
        same_plan_entries = [
            e for e in ctx["existing_by_emp_date"].get((employee_id, shift_date), []) if e.plan_id == plan.id and e.cancelled_at is None
        ]
        existing_same_plan = same_plan_entries[0] if same_plan_entries else None
        allow_split = bool(plan.allow_split_shifts or getattr(shift_obj, "split_shift_allowed", False))
        if existing_same_plan and not replace_existing and not allow_split:
            raise AppException(
                message="Roster entry already exists for this employee on this date. Use PUT /rosters/{id} or set replace_existing=true.",
                status_code=409,
            )

        conflicts = await self._detect_entry_conflicts(
            company_id=company_id,
            emp=emp,
            shift_date=shift_date,
            shift_id=shift_id,
            shift_type_val=st_enum.value,
            start_t=s_time,
            end_t=e_time,
            exclude_entry_id=existing_same_plan.id if existing_same_plan and replace_existing else None,
            plan=plan,
            ctx=ctx,
            ignore_duplicate=replace_existing,
        )
        self._enforce_conflicts(conflicts, override_conflict=override_conflict)

        # R26/R27/R28 Compliance validation when RosterPolicy defines limits
        comp_tz = await get_company_tz(self.db, str(company_id))
        emp_tz = await get_employee_tz(self.db, emp, fallback_company_tz=comp_tz)
        emp_pol = select_policy_for_employee(ctx["policy_map"], company_id, branch_id=emp.branch_id, department_id=emp.department_id)
        await RosterComplianceEngine(self.db).validate_employee_day_compliance(
            company_id=company_id,
            employee=emp,
            shift_date=shift_date,
            start_t=s_time,
            end_t=e_time,
            break_minutes=int(brk_mins or 0),
            shift_type=st_enum,
            policy=emp_pol,
            tz=emp_tz,
            exclude_entry_id=existing_same_plan.id if existing_same_plan and replace_existing else None,
            allow_override=override_conflict,
            override_reason=override_reason,
            actor_claims={"role": actor_role} if actor_role else None,
            actor_id=actor_id,
        )

        approval = EntryApprovalStatus.APPROVED if publish_immediately else EntryApprovalStatus.PENDING
        pub_active = bool(publish_immediately and plan.status == ShiftPlanStatus.PUBLISHED)

        if existing_same_plan and replace_existing:
            prev_snap = self._entry_snapshot(existing_same_plan)
            existing_same_plan.shift_type = st_enum
            existing_same_plan.shift_id = shift_id
            existing_same_plan.start_time = s_time
            existing_same_plan.end_time = e_time
            existing_same_plan.break_duration_minutes = brk_mins
            existing_same_plan.work_location = work_location
            existing_same_plan.notes = notes
            existing_same_plan.is_override = override_conflict
            existing_same_plan.override_reason = override_reason if override_conflict else None
            existing_same_plan.approval_status = approval
            existing_same_plan.is_published_active = pub_active
            existing_same_plan.approved_by = actor_id if publish_immediately else None
            existing_same_plan.approved_at = datetime.now(timezone.utc) if publish_immediately else None
            existing_same_plan.version = int(existing_same_plan.version or 1) + 1
            existing_same_plan.updated_by = actor_id
            existing_same_plan.updated_at = datetime.now(timezone.utc)
            self._apply_entry_snapshot_metadata(
                existing_same_plan, shift_obj, emp_tz, ctx["versions_by_shift"].get(shift_id, []) if shift_id else []
            )
            entry = existing_same_plan
            action_label = "ENTRY_REPLACED"
            await self._add_revision_async(
                company_id=company_id,
                plan_id=plan.id,
                entry_id=entry.id,
                employee_id=emp.id,
                action=action_label,
                actor_id=actor_id,
                reason=override_reason,
                previous_state=prev_snap,
                new_state=self._entry_snapshot(entry),
            )
        else:
            next_split_idx = (max((e.split_index for e in same_plan_entries), default=0) + 1) if (allow_split and same_plan_entries) else 1
            entry = ShiftPlanEntry(
                plan_id=plan.id,
                company_id=company_id,
                employee_id=employee_id,
                shift_date=shift_date,
                split_index=next_split_idx,
                shift_type=st_enum,
                shift_id=shift_id,
                start_time=s_time,
                end_time=e_time,
                break_duration_minutes=brk_mins,
                work_location=work_location,
                notes=notes,
                approval_status=approval,
                is_published_active=pub_active,
                is_override=override_conflict,
                override_reason=override_reason if override_conflict else None,
                approved_by=actor_id if publish_immediately else None,
                approved_at=datetime.now(timezone.utc) if publish_immediately else None,
                source="MANUAL",
                version=1,
                created_by=actor_id,
                updated_by=actor_id,
            )
            self._apply_entry_snapshot_metadata(
                entry, shift_obj, emp_tz, ctx["versions_by_shift"].get(shift_id, []) if shift_id else []
            )
            self.db.add(entry)
            await self.db.flush()
            await self._add_revision_async(
                company_id=company_id,
                plan_id=plan.id,
                entry_id=entry.id,
                employee_id=emp.id,
                action="ENTRY_CREATED",
                actor_id=actor_id,
                reason=override_reason,
                new_state=self._entry_snapshot(entry),
            )

        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=actor_id,
            employee_id=emp.id,
            entity_type="shift_plan_entry",
            entity_id=str(entry.id),
            action="ENTRY_REPLACED" if (existing_same_plan and replace_existing) else "ENTRY_CREATED",
            new_values=self._entry_snapshot(entry),
            reason=override_reason,
        )

        if pub_active and emp.user_id:
            await self._notify_roster_users(
                company_id=company_id,
                recipient_ids=[emp.user_id],
                actor_id=actor_id,
                notif_type="ROSTER_UPDATED",
                title="Shift Roster Updated",
                body=f"A {st_enum.value} shift has been published for you on {shift_date.isoformat()}.",
                dedupe_key=f"entry:{entry.id}:v{entry.version}",
                entity_type="shift_plan_entry",
                entity_id=str(entry.id),
            )

        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise AppException(
                message="Authoritative roster conflict: another published entry already exists for this employee and date.",
                status_code=409,
            ) from exc
        await self.db.refresh(entry)
        await self._invalidate_cache_safe(company_id)
        return self._serialize_entry(entry, emp, shift_obj, plan)

    async def update_entry(
        self,
        entry_id: uuid.UUID,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        shift_date: Optional[date] = None,
        shift_id: Optional[uuid.UUID] = None,
        shift_type: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        break_duration_minutes: Optional[int] = None,
        work_location: Optional[str] = None,
        notes: Optional[str] = None,
        expected_version: Optional[int] = None,
        override_conflict: bool = False,
        override_reason: Optional[str] = None,
        reason: Optional[str] = None,
        fields_set: Optional[set[str]] = None,
    ) -> Dict[str, Any]:
        fields_set = fields_set or set()
        row = (
            await self.db.execute(
                select(ShiftPlanEntry, ShiftPlan)
                .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                .where(ShiftPlanEntry.id == entry_id, ShiftPlanEntry.company_id == company_id)
                .with_for_update()
            )
        ).first()
        if not row:
            raise AppException(message="Roster entry not found.", status_code=404)
        entry, plan = row

        if plan.status in (ShiftPlanStatus.ARCHIVED, ShiftPlanStatus.LOCKED):
            raise AppException(message=f"Cannot modify entries inside a {plan.status.value.lower()} roster plan (R20).", status_code=409)
        if plan.status == ShiftPlanStatus.PUBLISHED and not ((reason and reason.strip()) or (override_reason and override_reason.strip())):
            raise AppException(
                message="Published roster modifications require an explicit revision reason (R20).",
                status_code=400,
            )
        if expected_version is not None and int(entry.version or 1) != expected_version:
            raise AppException(
                message=f"Stale roster entry version (expected {expected_version}, current {entry.version}).",
                status_code=409,
            )

        emp = (
            await self.db.execute(
                select(Employee).where(
                    Employee.id == entry.employee_id,
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                )
            )
        ).scalars().first()
        if not emp:
            raise AppException(message="Employee not found in this company.", status_code=404)

        # Ensure original date isn't locked either if moving dates
        await assert_attendance_period_editable(self.db, company_id, entry.shift_date, action="update roster entry")

        prev_snap = self._entry_snapshot(entry)
        target_date = shift_date or entry.shift_date
        target_shift_id = shift_id if "shift_id" in fields_set else entry.shift_id
        shift_obj = await self._load_active_shift(company_id, target_shift_id) if target_shift_id else None

        req_st = shift_type if shift_type is not None else (
            entry.shift_type.value if isinstance(entry.shift_type, ShiftType) else str(entry.shift_type)
        )
        req_start = start_time if "start_time" in fields_set else (
            entry.start_time.strftime("%H:%M") if entry.start_time else None
        )
        req_end = end_time if "end_time" in fields_set else (
            entry.end_time.strftime("%H:%M") if entry.end_time else None
        )
        if shift_obj and "shift_id" in fields_set and shift_id is not None:
            if "start_time" not in fields_set:
                req_start = _to_time_or_none(shift_obj.start_time).strftime("%H:%M")
            if "end_time" not in fields_set:
                req_end = _to_time_or_none(shift_obj.end_time).strftime("%H:%M")
            if "shift_type" not in fields_set:
                req_st = ShiftType.NIGHT.value if _to_time_or_none(shift_obj.end_time) < _to_time_or_none(shift_obj.start_time) else ShiftType.DAY.value

        req_brk = break_duration_minutes if "break_duration_minutes" in fields_set else entry.break_duration_minutes
        st_enum, s_time, e_time, brk_mins = self._resolve_shift_fields(shift_obj, req_st, req_start, req_end, req_brk)

        ctx = await self._load_validation_context(company_id, [emp.id], target_date, target_date)
        conflicts = await self._detect_entry_conflicts(
            company_id=company_id,
            emp=emp,
            shift_date=target_date,
            shift_id=target_shift_id,
            shift_type_val=st_enum.value,
            start_t=s_time,
            end_t=e_time,
            exclude_entry_id=entry.id,
            plan=plan,
            ctx=ctx,
        )
        self._enforce_conflicts(conflicts, override_conflict=override_conflict)

        entry.shift_date = target_date
        entry.shift_id = target_shift_id
        entry.shift_type = st_enum
        entry.start_time = s_time
        entry.end_time = e_time
        entry.break_duration_minutes = brk_mins
        if "work_location" in fields_set:
            entry.work_location = work_location
        if "notes" in fields_set:
            entry.notes = notes
        if override_conflict:
            entry.is_override = True
            entry.override_reason = override_reason
        entry.version = int(entry.version or 1) + 1
        entry.updated_by = actor_id
        entry.updated_at = datetime.now(timezone.utc)
        comp_tz = await get_company_tz(self.db, str(company_id))
        emp_tz = await get_employee_tz(self.db, emp, fallback_company_tz=comp_tz)
        self._apply_entry_snapshot_metadata(
            entry, shift_obj, emp_tz, ctx["versions_by_shift"].get(target_shift_id, []) if target_shift_id else []
        )

        await self._add_revision_async(
            company_id=company_id,
            plan_id=plan.id,
            entry_id=entry.id,
            employee_id=emp.id,
            action="ENTRY_UPDATED",
            actor_id=actor_id,
            reason=override_reason or reason,
            previous_state=prev_snap,
            new_state=self._entry_snapshot(entry),
        )
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=actor_id,
            employee_id=emp.id,
            entity_type="shift_plan_entry",
            entity_id=str(entry.id),
            action="ENTRY_UPDATED",
            previous_values=prev_snap,
            new_values=self._entry_snapshot(entry),
            reason=override_reason or reason,
        )
        if entry.is_published_active and emp.user_id:
            await self._notify_roster_users(
                company_id=company_id,
                recipient_ids=[emp.user_id],
                actor_id=actor_id,
                notif_type="ROSTER_UPDATED",
                title="Published Roster Entry Updated",
                body=f"Your roster entry for {entry.shift_date.isoformat()} was updated ({st_enum.value}).",
                dedupe_key=f"entry_upd:{entry.id}:v{entry.version}",
                entity_type="shift_plan_entry",
                entity_id=str(entry.id),
            )

        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise AppException(message="Conflicting roster entry exists for target date.", status_code=409) from exc
        await self.db.refresh(entry)
        await self._invalidate_cache_safe(company_id)
        return self._serialize_entry(entry, emp, shift_obj, plan)

    async def approve_entry(
        self,
        entry_id: uuid.UUID,
        company_id: uuid.UUID,
        reviewer_id: uuid.UUID,
        *,
        reviewer_role: Optional[str] = None,
        note: Optional[str] = None,
        override_conflict: bool = False,
        override_reason: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        row = (
            await self.db.execute(
                select(ShiftPlanEntry, ShiftPlan)
                .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                .where(ShiftPlanEntry.id == entry_id, ShiftPlanEntry.company_id == company_id)
                .with_for_update()
            )
        ).first()
        if not row:
            raise AppException(message="Roster entry not found.", status_code=404)
        entry, plan = row
        if plan.status == ShiftPlanStatus.ARCHIVED:
            raise AppException(message="Cannot approve entry in an archived roster plan.", status_code=409)
        if expected_version is not None and int(entry.version or 1) != expected_version:
            raise AppException(message="Stale roster entry version.", status_code=409)

        emp = (
            await self.db.execute(
                select(Employee).where(
                    Employee.id == entry.employee_id,
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                )
            )
        ).scalars().first()
        if not emp:
            raise AppException(message="Employee not found in company.", status_code=404)

        if emp.user_id and emp.user_id == reviewer_id:
            raise AppException(message="Cannot self-approve your own roster entry.", status_code=403)
        if (reviewer_role or "").lower() == "manager":
            await self._assert_manager_owns_employee(company_id, reviewer_id, emp)

        ctx = await self._load_validation_context(company_id, [emp.id], entry.shift_date, entry.shift_date)
        st_val = entry.shift_type.value if isinstance(entry.shift_type, ShiftType) else str(entry.shift_type)
        conflicts = await self._detect_entry_conflicts(
            company_id=company_id,
            emp=emp,
            shift_date=entry.shift_date,
            shift_id=entry.shift_id,
            shift_type_val=st_val,
            start_t=entry.start_time,
            end_t=entry.end_time,
            exclude_entry_id=entry.id,
            plan=plan,
            ctx=ctx,
        )
        self._enforce_conflicts(conflicts, override_conflict=override_conflict or bool(entry.is_override))

        prev_snap = self._entry_snapshot(entry)
        entry.approval_status = EntryApprovalStatus.APPROVED
        entry.approved_by = reviewer_id
        entry.approved_at = datetime.now(timezone.utc)
        entry.rejected_by = None
        entry.rejection_reason = None
        if override_conflict:
            entry.is_override = True
            entry.override_reason = override_reason
        if plan.status == ShiftPlanStatus.PUBLISHED:
            entry.is_published_active = True
        if note:
            entry.notes = f"{entry.notes} | Approved: {note}".strip(" |") if entry.notes else note
        entry.version = int(entry.version or 1) + 1
        entry.updated_by = reviewer_id
        entry.updated_at = datetime.now(timezone.utc)

        await self._add_revision_async(
            company_id=company_id,
            plan_id=plan.id,
            entry_id=entry.id,
            employee_id=emp.id,
            action="ENTRY_APPROVED",
            actor_id=reviewer_id,
            approval_by=reviewer_id,
            approved_at=entry.approved_at,
            reason=override_reason or note,
            previous_state=prev_snap,
            new_state=self._entry_snapshot(entry),
        )
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=reviewer_id,
            employee_id=emp.id,
            entity_type="shift_plan_entry",
            entity_id=str(entry.id),
            action="ENTRY_APPROVED",
            previous_values=prev_snap,
            new_values=self._entry_snapshot(entry),
            reason=override_reason or note,
        )
        if plan.status == ShiftPlanStatus.PUBLISHED and emp.user_id:
            await self._notify_roster_users(
                company_id=company_id,
                recipient_ids=[emp.user_id],
                actor_id=reviewer_id,
                notif_type="ROSTER_APPROVED",
                title="Roster Schedule Approved",
                body=f"Your roster assignment for {entry.shift_date.isoformat()} is now approved and active.",
                dedupe_key=f"entry_app:{entry.id}:v{entry.version}",
                entity_type="shift_plan_entry",
                entity_id=str(entry.id),
            )

        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise AppException(
                message="Authoritative published schedule already exists for this employee and date.",
                status_code=409,
            ) from exc
        await self.db.refresh(entry)
        await self._invalidate_cache_safe(company_id)
        shift_obj = await self._load_active_shift(company_id, entry.shift_id) if entry.shift_id else None
        return self._serialize_entry(entry, emp, shift_obj, plan)

    async def reject_entry(
        self,
        entry_id: uuid.UUID,
        company_id: uuid.UUID,
        reviewer_id: uuid.UUID,
        reason: str,
        *,
        reviewer_role: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        row = (
            await self.db.execute(
                select(ShiftPlanEntry, ShiftPlan)
                .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                .where(ShiftPlanEntry.id == entry_id, ShiftPlanEntry.company_id == company_id)
                .with_for_update()
            )
        ).first()
        if not row:
            raise AppException(message="Roster entry not found.", status_code=404)
        entry, plan = row
        if plan.status == ShiftPlanStatus.ARCHIVED:
            raise AppException(message="Cannot reject entry in an archived roster plan.", status_code=409)
        if expected_version is not None and int(entry.version or 1) != expected_version:
            raise AppException(message="Stale roster entry version.", status_code=409)

        emp = (
            await self.db.execute(
                select(Employee).where(Employee.id == entry.employee_id, Employee.company_id == company_id)
            )
        ).scalars().first()
        if emp and (reviewer_role or "").lower() == "manager":
            await self._assert_manager_owns_employee(company_id, reviewer_id, emp)

        await assert_attendance_period_editable(self.db, company_id, entry.shift_date, action="reject roster entry")

        prev_snap = self._entry_snapshot(entry)
        entry.approval_status = EntryApprovalStatus.REJECTED
        entry.is_published_active = False
        entry.rejected_by = reviewer_id
        entry.rejection_reason = reason
        entry.version = int(entry.version or 1) + 1
        entry.updated_by = reviewer_id
        entry.updated_at = datetime.now(timezone.utc)

        await self._add_revision_async(
            company_id=company_id,
            plan_id=plan.id,
            entry_id=entry.id,
            employee_id=entry.employee_id,
            action="ENTRY_REJECTED",
            actor_id=reviewer_id,
            reason=reason,
            previous_state=prev_snap,
            new_state=self._entry_snapshot(entry),
        )
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=reviewer_id,
            employee_id=entry.employee_id,
            entity_type="shift_plan_entry",
            entity_id=str(entry.id),
            action="ENTRY_REJECTED",
            previous_values=prev_snap,
            new_values=self._entry_snapshot(entry),
            reason=reason,
        )
        if emp and emp.user_id:
            await self._notify_roster_users(
                company_id=company_id,
                recipient_ids=[emp.user_id],
                actor_id=reviewer_id,
                notif_type="ROSTER_REJECTED",
                title="Roster Entry Rejected",
                body=f"Your roster entry for {entry.shift_date.isoformat()} was rejected: {reason}",
                dedupe_key=f"entry_rej:{entry.id}:v{entry.version}",
                entity_type="shift_plan_entry",
                entity_id=str(entry.id),
            )

        await self.db.commit()
        await self.db.refresh(entry)
        await self._invalidate_cache_safe(company_id)
        shift_obj = await self._load_active_shift(company_id, entry.shift_id) if entry.shift_id else None
        return self._serialize_entry(entry, emp, shift_obj, plan)

    async def delete_entry(
        self,
        entry_id: uuid.UUID,
        company_id: uuid.UUID,
        actor_id: Optional[uuid.UUID] = None,
    ) -> bool:
        row = (
            await self.db.execute(
                select(ShiftPlanEntry, ShiftPlan)
                .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                .where(ShiftPlanEntry.id == entry_id, ShiftPlanEntry.company_id == company_id)
                .with_for_update()
            )
        ).first()
        if not row:
            raise AppException(message="Roster entry not found.", status_code=404)
        entry, plan = row
        if plan.status in (ShiftPlanStatus.ARCHIVED, ShiftPlanStatus.LOCKED):
            raise AppException(message=f"Cannot delete entries from a {plan.status.value.lower()} roster plan (R20).", status_code=409)

        await assert_attendance_period_editable(self.db, company_id, entry.shift_date, action="delete roster entry")

        att_exists = (
            await self.db.execute(
                select(Attendance.id).where(
                    Attendance.company_id == company_id,
                    Attendance.employee_id == entry.employee_id,
                    Attendance.date == entry.shift_date,
                    or_(Attendance.check_out_time.isnot(None), Attendance.verified == True),
                )
            )
        ).scalar_one_or_none()
        if att_exists:
            raise AppException(
                message="Cannot delete roster entry for a date with finalized/verified attendance.",
                status_code=409,
            )

        await self._add_revision_async(
            company_id=company_id,
            plan_id=plan.id,
            entry_id=None,
            employee_id=entry.employee_id,
            action="ENTRY_DELETED",
            actor_id=actor_id,
            previous_state=self._entry_snapshot(entry),
        )
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=actor_id,
            employee_id=entry.employee_id,
            entity_type="shift_plan_entry",
            entity_id=str(entry.id),
            action="ENTRY_DELETED",
            previous_values=self._entry_snapshot(entry),
        )
        await self.db.delete(entry)
        await self.db.commit()
        await self._invalidate_cache_safe(company_id)
        return True

    # ─────────────────────────────────────────────────────────────────────────
    # Transactional Bulk Creation & Validated CSV Import
    # ─────────────────────────────────────────────────────────────────────────

    async def bulk_create_entries(
        self,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        employee_ids: List[uuid.UUID],
        dates: Optional[List[date]],
        start_date: Optional[date],
        end_date: Optional[date],
        plan_id: Optional[uuid.UUID] = None,
        shift_id: Optional[uuid.UUID] = None,
        shift_type: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        break_duration_minutes: Optional[int] = None,
        work_location: Optional[str] = None,
        notes: Optional[str] = None,
        override_conflict: bool = False,
        override_reason: Optional[str] = None,
        replace_existing: bool = False,
        publish_immediately: bool = False,
        partial_mode: bool = False,
        actor_role: Optional[str] = None,
    ) -> Dict[str, Any]:
        if publish_immediately and canonical_roster_role({"role": actor_role}) not in {
            RoleEnum.ORG_OWNER.value,
            RoleEnum.HR_ADMIN.value,
            RoleEnum.IT_ADMIN.value,
        }:
            raise AppException(message="Only administrators may publish bulk rosters immediately.", status_code=403)

        if dates:
            date_list = sorted(set(dates))
        else:
            date_list = [start_date + timedelta(days=i) for i in range((end_date - start_date).days + 1)]

        if len(employee_ids) * len(date_list) > MAX_ROSTER_BULK_ROWS:
            raise AppException(
                message=f"Bulk operation limited to {MAX_ROSTER_BULK_ROWS} rows.",
                status_code=400,
            )

        shift_obj = await self._load_active_shift(company_id, shift_id) if shift_id else None
        st_enum, s_time, e_time, brk_mins = self._resolve_shift_fields(
            shift_obj, shift_type, start_time, end_time, break_duration_minutes
        )

        rows_input: List[Dict[str, Any]] = []
        row_num = 1
        for emp_id in employee_ids:
            for d in date_list:
                rows_input.append({
                    "row_number": row_num,
                    "employee_id": emp_id,
                    "shift_date": d,
                    "shift_obj": shift_obj,
                    "shift_id": shift_id,
                    "shift_type": st_enum,
                    "start_time": s_time,
                    "end_time": e_time,
                    "break_duration_minutes": brk_mins,
                    "work_location": work_location,
                    "notes": notes,
                    "override_conflict": override_conflict,
                    "override_reason": override_reason,
                })
                row_num += 1

        return await self._execute_batch_rows(
            company_id=company_id,
            actor_id=actor_id,
            rows=rows_input,
            plan_id=plan_id,
            replace_existing=replace_existing,
            publish_immediately=publish_immediately,
            partial_mode=partial_mode,
        )

    async def import_csv(
        self,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        file: UploadFile,
        *,
        plan_id: Optional[uuid.UUID] = None,
        replace_existing: bool = False,
        publish_immediately: bool = False,
        partial_mode: bool = False,
        actor_role: Optional[str] = None,
    ) -> Dict[str, Any]:
        if publish_immediately and canonical_roster_role({"role": actor_role}) not in {
            RoleEnum.ORG_OWNER.value,
            RoleEnum.HR_ADMIN.value,
            RoleEnum.IT_ADMIN.value,
        }:
            raise AppException(message="Only administrators may publish imported rosters immediately.", status_code=403)

        filename = (file.filename or "").lower()
        if not filename.endswith(".csv"):
            raise AppException(message="Only .csv files are accepted for roster CSV import.", status_code=400)

        raw_bytes = await file.read()
        if not raw_bytes:
            raise AppException(message="Uploaded CSV file is empty.", status_code=400)
        if len(raw_bytes) > MAX_ROSTER_CSV_BYTES:
            raise AppException(message="CSV file exceeds maximum size of 5 MB.", status_code=400)

        try:
            text_content = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise AppException(message="CSV must be UTF-8 encoded.", status_code=400) from exc

        reader = csv.DictReader(io.StringIO(text_content))
        if not reader.fieldnames:
            raise AppException(message="CSV header row is missing.", status_code=400)

        raw_rows = list(reader)
        if not raw_rows:
            raise AppException(message="CSV contains no data rows.", status_code=400)
        if len(raw_rows) > MAX_ROSTER_BULK_ROWS:
            raise AppException(
                message=f"CSV contains {len(raw_rows)} rows; maximum allowed is {MAX_ROSTER_BULK_ROWS}.",
                status_code=400,
            )

        # Preload active company employees and shifts once (zero N+1 resolution)
        comp_emps = list(
            (
                await self.db.execute(
                    select(Employee).where(
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,
                        Employee.is_active == True,
                    )
                )
            ).scalars().all()
        )
        emp_by_uuid = {e.id: e for e in comp_emps}
        emp_by_code = {e.employee_id.strip().lower(): e for e in comp_emps if e.employee_id}
        emp_by_email = {e.company_email.strip().lower(): e for e in comp_emps if getattr(e, "company_email", None)}

        comp_shifts = list(
            (
                await self.db.execute(
                    select(Shift).where(
                        Shift.company_id == company_id,
                        Shift.deleted_at.is_(None),
                    )
                )
            ).scalars().all()
        )
        shift_by_uuid = {s.id: s for s in comp_shifts}
        shift_by_code = {s.code.strip().lower(): s for s in comp_shifts if s.code}
        shift_by_name = {s.name.strip().lower(): s for s in comp_shifts if s.name}

        row_errors: List[Dict[str, Any]] = []
        valid_rows: List[Dict[str, Any]] = []
        seen_in_csv: set[Tuple[uuid.UUID, date]] = set()

        for idx, raw in enumerate(raw_rows, start=2):
            norm = {str(k or "").strip().lower(): (str(v).strip() if v is not None else "") for k, v in raw.items()}

            # 1) Resolve employee
            emp: Optional[Employee] = None
            raw_emp_id = norm.get("employee_id") or ""
            raw_emp_code = norm.get("employee_code") or ""
            raw_emp_email = norm.get("email") or norm.get("company_email") or ""
            if raw_emp_id:
                try:
                    emp = emp_by_uuid.get(uuid.UUID(raw_emp_id))
                except ValueError:
                    emp = emp_by_code.get(raw_emp_id.lower())
            elif raw_emp_code:
                emp = emp_by_code.get(raw_emp_code.lower())
            elif raw_emp_email:
                emp = emp_by_email.get(raw_emp_email.lower())
            if emp is None:
                row_errors.append({
                    "row": idx,
                    "error": "INVALID_EMPLOYEE",
                    "detail": "Employee identifier not found or inactive in this company.",
                })
                continue

            # 2) Parse date
            raw_date = norm.get("shift_date") or norm.get("date") or ""
            try:
                parsed_date = date.fromisoformat(raw_date)
            except ValueError:
                row_errors.append({
                    "row": idx,
                    "error": "INVALID_DATE",
                    "detail": f"Invalid ISO date '{raw_date}'. Use YYYY-MM-DD.",
                })
                continue

            # 3) Intra-CSV duplicate protection
            dup_key = (emp.id, parsed_date)
            if dup_key in seen_in_csv:
                row_errors.append({
                    "row": idx,
                    "error": "DUPLICATE_IN_FILE",
                    "detail": f"Duplicate entry in CSV for employee {emp.employee_id} on {parsed_date.isoformat()}.",
                })
                continue
            seen_in_csv.add(dup_key)

            # 4) Resolve optional Shift reference
            matched_shift: Optional[Shift] = None
            raw_sid = norm.get("shift_id") or ""
            raw_scode = norm.get("shift_code") or ""
            raw_sname = norm.get("shift_name") or norm.get("shift") or ""
            if raw_sid:
                try:
                    matched_shift = shift_by_uuid.get(uuid.UUID(raw_sid))
                except ValueError:
                    matched_shift = None
                if matched_shift is None or not matched_shift.is_active:
                    row_errors.append({
                        "row": idx,
                        "error": "INVALID_SHIFT",
                        "detail": f"Shift ID '{raw_sid}' not found or inactive.",
                    })
                    continue
            elif raw_scode:
                matched_shift = shift_by_code.get(raw_scode.lower())
                if matched_shift is None or not matched_shift.is_active:
                    row_errors.append({
                        "row": idx,
                        "error": "INVALID_SHIFT",
                        "detail": f"Shift code '{raw_scode}' not found or inactive.",
                    })
                    continue
            elif raw_sname:
                matched_shift = shift_by_name.get(raw_sname.lower())
                if matched_shift is None or not matched_shift.is_active:
                    row_errors.append({
                        "row": idx,
                        "error": "INVALID_SHIFT",
                        "detail": f"Shift name '{raw_sname}' not found or inactive.",
                    })
                    continue

            # 5) Shift type + times + break + override
            try:
                st_enum, s_time, e_time, brk_mins = self._resolve_shift_fields(
                    matched_shift,
                    norm.get("shift_type") or None,
                    norm.get("start_time") or None,
                    norm.get("end_time") or None,
                    int(norm["break_duration_minutes"]) if norm.get("break_duration_minutes") else None,
                )
            except (AppException, InvalidTimeFormatError, ValueError) as exc:
                msg = exc.message if isinstance(exc, AppException) else str(exc)
                row_errors.append({"row": idx, "error": "INVALID_SCHEDULE_FIELDS", "detail": msg})
                continue

            raw_ov = (norm.get("override_conflict") or "").lower() in {"1", "true", "yes"}
            ov_reason = norm.get("override_reason") or None
            if raw_ov and not (ov_reason and len(ov_reason) >= 5):
                row_errors.append({
                    "row": idx,
                    "error": "MISSING_OVERRIDE_REASON",
                    "detail": "override_reason (>= 5 chars) required when override_conflict is true.",
                })
                continue

            valid_rows.append({
                "row_number": idx,
                "employee_id": emp.id,
                "shift_date": parsed_date,
                "shift_obj": matched_shift,
                "shift_id": matched_shift.id if matched_shift else None,
                "shift_type": st_enum,
                "start_time": s_time,
                "end_time": e_time,
                "break_duration_minutes": brk_mins,
                "work_location": norm.get("work_location") or norm.get("location") or None,
                "notes": norm.get("notes") or None,
                "override_conflict": raw_ov,
                "override_reason": ov_reason,
            })

        if row_errors and not partial_mode:
            raise AppException(
                message=f"CSV import failed validation with {len(row_errors)} row error(s); no records were imported.",
                status_code=400 if all(e["error"] != "DUPLICATE_IN_FILE" for e in row_errors) else 409,
                errors=row_errors,
            )

        result = await self._execute_batch_rows(
            company_id=company_id,
            actor_id=actor_id,
            rows=valid_rows,
            plan_id=plan_id,
            replace_existing=replace_existing,
            publish_immediately=publish_immediately,
            partial_mode=partial_mode,
            preexisting_errors=row_errors,
        )
        return result

    async def _execute_batch_rows(
        self,
        *,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        rows: List[Dict[str, Any]],
        plan_id: Optional[uuid.UUID],
        replace_existing: bool,
        publish_immediately: bool,
        partial_mode: bool,
        preexisting_errors: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        errors_list: List[Dict[str, Any]] = list(preexisting_errors or [])
        if not rows:
            if errors_list and not partial_mode:
                raise AppException(message="No valid rows to import.", status_code=400, errors=errors_list)
            return {
                "created": 0,
                "updated": 0,
                "failed": len(errors_list),
                "total": 0,
                "errors": errors_list,
            }

        emp_ids = list({r["employee_id"] for r in rows})
        dates = [r["shift_date"] for r in rows]
        min_d, max_d = min(dates), max(dates)

        # Lock target employees in deterministic UUID order (R19) and load validation context
        emp_rows = list(
            (
                await self.db.execute(
                    select(Employee)
                    .where(
                        Employee.id.in_(sorted(set(emp_ids))),
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,
                    )
                    .order_by(Employee.id.asc())
                    .with_for_update()
                )
            ).scalars().all()
        )
        emp_by_id = {e.id: e for e in emp_rows}
        ctx = await self._load_validation_context(company_id, emp_ids, min_d, max_d)

        # Resolve target plans once per month or explicit plan_id
        plans_by_month: Dict[Tuple[int, int], ShiftPlan] = {}
        explicit_plan: Optional[ShiftPlan] = None
        if plan_id is not None:
            explicit_plan = await self._resolve_target_plan(
                company_id=company_id,
                plan_id=plan_id,
                shift_date=min_d,
                actor_id=actor_id,
                for_publish=publish_immediately,
            )

        # Track intra-batch created entries for cross-midnight adjacency checks across dates in same batch
        batch_planned: Dict[Tuple[uuid.UUID, date], Tuple[str, Optional[time], Optional[time]]] = {}
        for r in rows:
            st_val = r["shift_type"].value if isinstance(r["shift_type"], ShiftType) else str(r["shift_type"])
            batch_planned[(r["employee_id"], r["shift_date"])] = (st_val, r["start_time"], r["end_time"])

        created = 0
        updated = 0
        affected_user_ids: set[uuid.UUID] = set()
        affected_plan_ids: set[uuid.UUID] = set()
        accepted_rows: List[Tuple[Dict[str, Any], ShiftPlan, Optional[ShiftPlanEntry], Employee]] = []

        for r in rows:
            emp = emp_by_id.get(r["employee_id"])
            if not emp:
                err = {
                    "row": r["row_number"],
                    "employee_id": str(r["employee_id"]),
                    "date": r["shift_date"].isoformat(),
                    "error": "INVALID_EMPLOYEE",
                    "detail": "Employee not found or inactive in this company.",
                }
                errors_list.append(err)
                continue

            d = r["shift_date"]
            if explicit_plan is not None:
                if not (explicit_plan.period_start <= d <= explicit_plan.period_end):
                    errors_list.append({
                        "row": r["row_number"],
                        "employee_id": str(emp.id),
                        "date": d.isoformat(),
                        "error": "OUTSIDE_PLAN_PERIOD",
                        "detail": f"Date {d.isoformat()} is outside target plan period.",
                    })
                    continue
                target_plan = explicit_plan
            else:
                mk = (d.year, d.month)
                if mk not in plans_by_month:
                    plans_by_month[mk] = await self._resolve_target_plan(
                        company_id=company_id,
                        plan_id=None,
                        shift_date=d,
                        actor_id=actor_id,
                        for_publish=publish_immediately,
                    )
                target_plan = plans_by_month[mk]

            existing_same_plan = next(
                (e for e in ctx["existing_by_emp_date"].get((emp.id, d), []) if e.plan_id == target_plan.id),
                None,
            )
            if existing_same_plan and not replace_existing:
                errors_list.append({
                    "row": r["row_number"],
                    "employee_id": str(emp.id),
                    "date": d.isoformat(),
                    "error": "DUPLICATE_ROSTER_ENTRY",
                    "detail": f"Roster entry already exists on {d.isoformat()}.",
                })
                continue

            st_val = r["shift_type"].value if isinstance(r["shift_type"], ShiftType) else str(r["shift_type"])
            conflicts = await self._detect_entry_conflicts(
                company_id=company_id,
                emp=emp,
                shift_date=d,
                shift_id=r["shift_id"],
                shift_type_val=st_val,
                start_t=r["start_time"],
                end_t=r["end_time"],
                exclude_entry_id=existing_same_plan.id if existing_same_plan and replace_existing else None,
                plan=target_plan,
                ctx=ctx,
                ignore_duplicate=replace_existing,
                extra_planned=batch_planned,
            )
            blocking = [
                c for c in conflicts
                if c["code"] in _HARD_CONFLICT_CODES or not r["override_conflict"]
            ]
            if blocking:
                errors_list.append({
                    "row": r["row_number"],
                    "employee_id": str(emp.id),
                    "date": d.isoformat(),
                    "error": blocking[0]["code"],
                    "detail": blocking[0]["message"],
                })
                continue

            accepted_rows.append((r, target_plan, existing_same_plan, emp))

        if errors_list and not partial_mode:
            await self.db.rollback()
            status_code = 409 if any(
                e["error"] in _HARD_CONFLICT_CODES or e["error"].endswith("_CONFLICT")
                for e in errors_list
            ) else 400
            raise AppException(
                message=f"Bulk roster validation failed on {len(errors_list)} row(s); rolled back atomically.",
                status_code=status_code,
                errors=errors_list,
            )

        approval = EntryApprovalStatus.APPROVED if publish_immediately else EntryApprovalStatus.PENDING
        now = datetime.now(timezone.utc)
        comp_tz = await get_company_tz(self.db, str(company_id))
        tz_cache: Dict[uuid.UUID, Any] = {}
        for r, target_plan, existing_same_plan, emp in accepted_rows:
            affected_plan_ids.add(target_plan.id)
            if emp.id not in tz_cache:
                tz_cache[emp.id] = await get_employee_tz(self.db, emp, fallback_company_tz=comp_tz)
            emp_tz = tz_cache[emp.id]
            sh_obj = ctx["shifts_by_id"].get(r["shift_id"]) if r["shift_id"] else None
            ver_list = ctx["versions_by_shift"].get(r["shift_id"], []) if r["shift_id"] else []
            pub_active = bool(
                publish_immediately
                and target_plan.status == ShiftPlanStatus.PUBLISHED
            )
            if existing_same_plan is not None and replace_existing:
                existing_same_plan.shift_type = r["shift_type"]
                existing_same_plan.shift_id = r["shift_id"]
                existing_same_plan.start_time = r["start_time"]
                existing_same_plan.end_time = r["end_time"]
                existing_same_plan.break_duration_minutes = r["break_duration_minutes"]
                existing_same_plan.work_location = r["work_location"]
                existing_same_plan.notes = r["notes"]
                existing_same_plan.is_override = r["override_conflict"]
                existing_same_plan.override_reason = r["override_reason"] if r["override_conflict"] else None
                existing_same_plan.approval_status = approval
                existing_same_plan.is_published_active = pub_active
                existing_same_plan.approved_by = actor_id if publish_immediately else None
                existing_same_plan.approved_at = now if publish_immediately else None
                existing_same_plan.version = int(existing_same_plan.version or 1) + 1
                existing_same_plan.updated_by = actor_id
                existing_same_plan.updated_at = now
                self._apply_entry_snapshot_metadata(existing_same_plan, sh_obj, emp_tz, ver_list)
                updated += 1
            else:
                entry = ShiftPlanEntry(
                    plan_id=target_plan.id,
                    company_id=company_id,
                    employee_id=emp.id,
                    shift_date=r["shift_date"],
                    shift_type=r["shift_type"],
                    shift_id=r["shift_id"],
                    start_time=r["start_time"],
                    end_time=r["end_time"],
                    break_duration_minutes=r["break_duration_minutes"],
                    work_location=r["work_location"],
                    notes=r["notes"],
                    approval_status=approval,
                    is_published_active=pub_active,
                    is_override=r["override_conflict"],
                    override_reason=r["override_reason"] if r["override_conflict"] else None,
                    approved_by=actor_id if publish_immediately else None,
                    approved_at=now if publish_immediately else None,
                    source="BULK_IMPORT",
                    version=1,
                    created_by=actor_id,
                    updated_by=actor_id,
                )
                self._apply_entry_snapshot_metadata(entry, sh_obj, emp_tz, ver_list)
                self.db.add(entry)
                created += 1

            if pub_active and emp.user_id:
                affected_user_ids.add(emp.user_id)

        if created or updated:
            for pid in affected_plan_ids:
                await self._add_revision_async(
                    company_id=company_id,
                    plan_id=pid,
                    action="BULK_IMPORT",
                    actor_id=actor_id,
                    affected_employee_ids=[str(eid) for eid in emp_by_id.keys()],
                    new_state={"created": created, "updated": updated, "publish_immediately": publish_immediately},
                )
            record_roster_audit(
                self.db,
                company_id=company_id,
                actor_id=actor_id,
                entity_type="shift_plan",
                entity_id=str(next(iter(affected_plan_ids))),
                action="ROSTER_BULK_SAVED",
                new_values={"created": created, "updated": updated, "failed": len(errors_list)},
            )
            self.db.add(
                create_audit_entry(
                    action="ROSTER_BULK_SAVED",
                    company_id=company_id,
                    user_id=actor_id,
                    entity_type="shift_plan",
                    entity_id=str(next(iter(affected_plan_ids))),
                    details=f"Bulk saved rosters: created={created}, updated={updated}, failed={len(errors_list)}",
                )
            )
            if publish_immediately and affected_user_ids:
                await self._notify_roster_users(
                    company_id=company_id,
                    recipient_ids=list(affected_user_ids),
                    actor_id=actor_id,
                    notif_type="ROSTER_PUBLISHED",
                    title="Work Schedule Updated",
                    body=f"Your roster between {min_d.isoformat()} and {max_d.isoformat()} has been updated.",
                    dedupe_key=f"bulk_pub:{next(iter(affected_plan_ids))}:{min_d}:{max_d}:{now.timestamp():.0f}",
                    entity_type="shift_plan",
                    entity_id=str(next(iter(affected_plan_ids))),
                )

        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise AppException(
                message="Bulk roster save conflicted with an existing authoritative published schedule.",
                status_code=409,
            ) from exc

        await self._invalidate_cache_safe(company_id)
        return {
            "created": created,
            "updated": updated,
            "failed": len(errors_list),
            "total": created + updated,
            "partial_mode": partial_mode,
            "status": approval.value,
            "errors": errors_list,
        }

    # ─────────────────────────────────────────────────────────────────────────
    # Read / Pagination / Revisions (Zero N+1)
    # ─────────────────────────────────────────────────────────────────────────

    async def list_entries(
        self,
        company_id: uuid.UUID,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        department: Optional[str] = None,
        employee_id: Optional[uuid.UUID] = None,
        shift_type: Optional[str] = None,
        plan_id: Optional[uuid.UUID] = None,
        approval_status: Optional[str] = None,
        plan_status: Optional[str] = None,
        include_drafts: bool = False,
        page: int = 1,
        limit: int = 50,
        *,
        allowed_employee_ids: Optional[set[uuid.UUID]] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """List roster entries using batch Shift + Manager lookups (zero N+1) with optional team scope."""
        if allowed_employee_ids is not None and not allowed_employee_ids:
            return [], 0
        stmt = (
            select(ShiftPlanEntry, Employee, ShiftPlan)
            .join(Employee, ShiftPlanEntry.employee_id == Employee.id)
            .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
            .where(
                ShiftPlanEntry.company_id == company_id,
                Employee.company_id == company_id,
                ShiftPlanEntry.cancelled_at.is_(None),
            )
        )
        if allowed_employee_ids is not None:
            stmt = stmt.where(ShiftPlanEntry.employee_id.in_(list(allowed_employee_ids)))
        if date_from:
            stmt = stmt.where(ShiftPlanEntry.shift_date >= date_from)
        if date_to:
            stmt = stmt.where(ShiftPlanEntry.shift_date <= date_to)
        if employee_id:
            stmt = stmt.where(ShiftPlanEntry.employee_id == employee_id)
        if department:
            stmt = stmt.where(func.lower(Employee.department) == department.strip().lower())
        if shift_type:
            st = _parse_shift_type_strict(shift_type)
            if st:
                stmt = stmt.where(cast(ShiftPlanEntry.shift_type, String) == st.value)
        if plan_id:
            stmt = stmt.where(ShiftPlanEntry.plan_id == plan_id)
        if approval_status:
            stmt = stmt.where(cast(ShiftPlanEntry.approval_status, String) == approval_status.strip().upper())
        elif not include_drafts:
            stmt = stmt.where(cast(ShiftPlanEntry.approval_status, String) == EntryApprovalStatus.APPROVED.value)

        if plan_status:
            stmt = stmt.where(cast(ShiftPlan.status, String) == plan_status.strip().upper())
        elif not include_drafts:
            stmt = stmt.where(cast(ShiftPlan.status, String) == ShiftPlanStatus.PUBLISHED.value)

        total = (await self.db.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
        rows = (
            await self.db.execute(
                stmt.order_by(ShiftPlanEntry.shift_date.asc(), Employee.first_name.asc())
                .offset((page - 1) * limit)
                .limit(limit)
            )
        ).all()

        if not rows:
            return [], int(total)

        shift_ids = {entry.shift_id for entry, _, _ in rows if entry.shift_id}
        mgr_ids = {emp.reporting_manager_id or emp.manager_id for _, emp, _ in rows if (emp.reporting_manager_id or emp.manager_id)}

        shifts_map: Dict[uuid.UUID, Shift] = {}
        if shift_ids:
            shifts_map = {
                s.id: s
                for s in (
                    await self.db.execute(
                        select(Shift).where(Shift.company_id == company_id, Shift.id.in_(shift_ids))
                    )
                ).scalars().all()
            }

        mgrs_map: Dict[uuid.UUID, str] = {}
        if mgr_ids:
            for mid, fn, ln in (
                await self.db.execute(
                    select(Employee.id, Employee.first_name, Employee.last_name).where(
                        Employee.company_id == company_id,
                        Employee.id.in_(mgr_ids),
                    )
                )
            ).all():
                mgrs_map[mid] = f"{fn} {ln}".strip()

        items = []
        for entry, emp, plan in rows:
            shift_obj = shifts_map.get(entry.shift_id) if entry.shift_id else None
            mgr_id = emp.reporting_manager_id or emp.manager_id
            items.append(
                self._serialize_entry(
                    entry,
                    emp,
                    shift_obj,
                    plan,
                    manager_name=mgrs_map.get(mgr_id) if mgr_id else None,
                )
            )
        return items, int(total)

    async def get_entry_detail(self, entry_id: uuid.UUID, company_id: uuid.UUID) -> Dict[str, Any]:
        row = (
            await self.db.execute(
                select(ShiftPlanEntry, Employee, ShiftPlan)
                .join(Employee, ShiftPlanEntry.employee_id == Employee.id)
                .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                .where(ShiftPlanEntry.id == entry_id, ShiftPlanEntry.company_id == company_id)
            )
        ).first()
        if not row:
            raise AppException(message="Roster entry not found.", status_code=404)
        entry, emp, plan = row
        shift_obj = await self._load_active_shift(company_id, entry.shift_id) if entry.shift_id else None
        return self._serialize_entry(entry, emp, shift_obj, plan)

    async def list_revisions(
        self,
        company_id: uuid.UUID,
        *,
        plan_id: Optional[uuid.UUID] = None,
        entry_id: Optional[uuid.UUID] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        stmt = select(ShiftPlanRevision).where(ShiftPlanRevision.company_id == company_id)
        if plan_id:
            stmt = stmt.where(ShiftPlanRevision.plan_id == plan_id)
        if entry_id:
            stmt = stmt.where(ShiftPlanRevision.entry_id == entry_id)
        revs = (
            await self.db.execute(
                stmt.order_by(ShiftPlanRevision.created_at.desc()).limit(limit)
            )
        ).scalars().all()
        return [
            {
                "id": str(rv.id),
                "plan_id": str(rv.plan_id) if rv.plan_id else None,
                "entry_id": str(rv.entry_id) if rv.entry_id else None,
                "revision_number": rv.revision_number,
                "action": rv.action,
                "actor_id": str(rv.actor_id) if rv.actor_id else None,
                "reason": rv.reason,
                "previous_state": rv.previous_data,
                "new_state": rv.new_data,
                "created_at": rv.created_at.isoformat() if rv.created_at else None,
            }
            for rv in revs
        ]

    # ─────────────────────────────────────────────────────────────────────────
    # Validation Context & Conflict Resolution Helpers
    # ─────────────────────────────────────────────────────────────────────────

    async def _load_active_shift(self, company_id: uuid.UUID, shift_id: Optional[uuid.UUID]) -> Optional[Shift]:
        if not shift_id:
            return None
        s = (
            await self.db.execute(
                select(Shift).where(
                    Shift.id == shift_id,
                    Shift.company_id == company_id,
                    Shift.deleted_at.is_(None),
                )
            )
        ).scalars().first()
        if not s:
            raise AppException(message="Shift not found in this company.", status_code=404)
        if not s.is_active:
            raise AppException(message="Cannot schedule an inactive or archived shift.", status_code=409)
        return s

    def _resolve_shift_fields(
        self,
        shift_obj: Optional[Shift],
        shift_type: Optional[str],
        start_time: Optional[str],
        end_time: Optional[str],
        break_duration_minutes: Optional[int],
    ) -> Tuple[ShiftType, Optional[time], Optional[time], Optional[int]]:
        st_enum = _parse_shift_type_strict(shift_type)
        s_t = _to_time_or_none(start_time)
        e_t = _to_time_or_none(end_time)
        brk = break_duration_minutes

        if shift_obj is not None:
            if s_t is None and e_t is None and (st_enum is None or st_enum not in _OFF_SHIFT_TYPES):
                s_t = _to_time_or_none(shift_obj.start_time)
                e_t = _to_time_or_none(shift_obj.end_time)
            if brk is None:
                brk = int(shift_obj.break_duration_minutes or 0)
            if st_enum is None:
                st_enum = ShiftType.NIGHT if (s_t and e_t and e_t < s_t) else ShiftType.DAY

        if st_enum is None:
            st_enum = ShiftType.DAY

        if st_enum in _OFF_SHIFT_TYPES:
            return st_enum, None, None, None

        if (s_t is None) != (e_t is None):
            raise AppException(
                message="start_time and end_time must be provided together for working shifts.",
                status_code=400,
            )
        if s_t is not None and e_t is not None and s_t == e_t:
            raise AppException(message="start_time must differ from end_time.", status_code=400)
        return st_enum, s_t, e_t, brk

    async def _resolve_target_plan(
        self,
        *,
        company_id: uuid.UUID,
        plan_id: Optional[uuid.UUID],
        shift_date: date,
        actor_id: Optional[uuid.UUID],
        for_publish: bool,
    ) -> ShiftPlan:
        if plan_id is not None:
            plan = (
                await self.db.execute(
                    select(ShiftPlan)
                    .where(ShiftPlan.id == plan_id, ShiftPlan.company_id == company_id)
                    .with_for_update()
                )
            ).scalars().first()
            if not plan:
                raise AppException(message="Roster plan not found.", status_code=404)
            if plan.status in (ShiftPlanStatus.ARCHIVED, ShiftPlanStatus.LOCKED):
                raise AppException(message=f"Cannot add entries to a {plan.status.value.lower()} roster plan.", status_code=409)
            if not (plan.period_start <= shift_date <= plan.period_end):
                raise AppException(
                    message=f"Date {shift_date.isoformat()} falls outside plan window ({plan.period_start.isoformat()}..{plan.period_end.isoformat()}).",
                    status_code=400,
                )
            return plan

        month_start = date(shift_date.year, shift_date.month, 1)
        month_end = (
            date(shift_date.year + 1, 1, 1) - timedelta(days=1)
            if shift_date.month == 12
            else date(shift_date.year, shift_date.month + 1, 1) - timedelta(days=1)
        )
        desired_status = ShiftPlanStatus.PUBLISHED if for_publish else ShiftPlanStatus.DRAFT
        plan = (
            await self.db.execute(
                select(ShiftPlan).where(
                    ShiftPlan.company_id == company_id,
                    cast(ShiftPlan.source, String) == ShiftPlanSource.MANUAL.value,
                    cast(ShiftPlan.status, String) == desired_status.value,
                    ShiftPlan.period_start <= shift_date,
                    ShiftPlan.period_end >= shift_date,
                )
                .order_by(ShiftPlan.created_at.desc())
                .limit(1)
            )
        ).scalars().first()
        if plan:
            return plan

        plan = ShiftPlan(
            company_id=company_id,
            plan_type="MONTHLY",
            period_start=month_start,
            period_end=month_end,
            source=ShiftPlanSource.MANUAL,
            status=desired_status,
            version=1,
            created_by=actor_id,
            updated_by=actor_id,
        )
        self.db.add(plan)
        await self.db.flush()
        return plan

    async def _load_validation_context(
        self,
        company_id: uuid.UUID,
        emp_ids: List[uuid.UUID],
        start_d: date,
        end_d: date,
    ) -> Dict[str, Any]:
        win_start = start_d - timedelta(days=1)
        win_end = end_d + timedelta(days=1)

        employees = {
            e.id: e
            for e in (
                await self.db.execute(
                    select(Employee).where(
                        Employee.id.in_(emp_ids),
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,
                    )
                )
            ).scalars().all()
        }

        entry_rows = (
            await self.db.execute(
                select(ShiftPlanEntry, ShiftPlan)
                .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                .where(
                    ShiftPlanEntry.company_id == company_id,
                    ShiftPlanEntry.employee_id.in_(emp_ids),
                    ShiftPlanEntry.shift_date >= win_start,
                    ShiftPlanEntry.shift_date <= win_end,
                    cast(ShiftPlan.status, String) != ShiftPlanStatus.ARCHIVED.value,
                )
            )
        ).all()
        existing_by_emp_date: Dict[Tuple[uuid.UUID, date], List[ShiftPlanEntry]] = {}
        plan_by_id: Dict[uuid.UUID, ShiftPlan] = {}
        ref_shift_ids: set[uuid.UUID] = set()
        for entry, plan in entry_rows:
            plan_by_id[plan.id] = plan
            existing_by_emp_date.setdefault((entry.employee_id, entry.shift_date), []).append(entry)
            if entry.shift_id:
                ref_shift_ids.add(entry.shift_id)

        assigns_by_emp: Dict[uuid.UUID, List[EmployeeShiftAssignment]] = {}
        for a in (
            await self.db.execute(
                select(EmployeeShiftAssignment)
                .where(
                    EmployeeShiftAssignment.company_id == company_id,
                    EmployeeShiftAssignment.employee_id.in_(emp_ids),
                    EmployeeShiftAssignment.effective_from <= win_end,
                    or_(
                        EmployeeShiftAssignment.effective_to.is_(None),
                        EmployeeShiftAssignment.effective_to >= win_start,
                    ),
                )
                .order_by(EmployeeShiftAssignment.effective_from.desc())
            )
        ).scalars().all():
            assigns_by_emp.setdefault(a.employee_id, []).append(a)
            ref_shift_ids.add(a.shift_id)

        shifts_by_id: Dict[uuid.UUID, Shift] = {
            s.id: s
            for s in (
                await self.db.execute(
                    select(Shift).where(Shift.company_id == company_id, Shift.deleted_at.is_(None))
                )
            ).scalars().all()
        }
        default_shift = next((s for s in shifts_by_id.values() if s.is_default), None)
        versions_by_shift: Dict[uuid.UUID, List[ShiftVersion]] = {}
        if shifts_by_id:
            for v in (
                await self.db.execute(
                    select(ShiftVersion)
                    .where(ShiftVersion.company_id == company_id, ShiftVersion.shift_id.in_(list(shifts_by_id.keys())))
                    .order_by(ShiftVersion.effective_from.desc(), ShiftVersion.version_number.desc())
                )
            ).scalars().all():
                versions_by_shift.setdefault(v.shift_id, []).append(v)

        policy_map = await preload_roster_policies(self.db, company_id)
        exit_map = await load_active_exit_map(self.db, company_id, emp_ids)
        weekly_off_map: Dict[uuid.UUID, List[EmployeeWeeklyOffSchedule]] = {}
        if emp_ids:
            for ws in (
                await self.db.execute(
                    select(EmployeeWeeklyOffSchedule).where(
                        EmployeeWeeklyOffSchedule.company_id == company_id,
                        EmployeeWeeklyOffSchedule.employee_id.in_(emp_ids),
                        EmployeeWeeklyOffSchedule.is_active == True,  # noqa: E712
                        EmployeeWeeklyOffSchedule.effective_from <= win_end,
                        or_(EmployeeWeeklyOffSchedule.effective_to.is_(None), EmployeeWeeklyOffSchedule.effective_to >= win_start),
                    )
                    .order_by(EmployeeWeeklyOffSchedule.effective_from.desc())
                )
            ).scalars().all():
                weekly_off_map.setdefault(ws.employee_id, []).append(ws)

        cs_wd = (
            await self.db.execute(
                select(CompanySettings.working_days).where(CompanySettings.company_id == company_id)
            )
        ).scalar_one_or_none()
        company_working_days = _normalize_working_days(cs_wd) if cs_wd else None

        # Mandatory non-archived holidays (plus legacy Holiday table scoped strictly by company_id)
        hc_rows = list(
            (
                await self.db.execute(
                    select(HolidayCalendar).where(
                        HolidayCalendar.company_id == company_id,
                        HolidayCalendar.is_archived == False,  # noqa: E712
                        HolidayCalendar.is_optional == False,  # noqa: E712
                    )
                )
            ).scalars().all()
        )
        legacy_h_rows = (
            await self.db.execute(
                select(Holiday).where(
                    Holiday.company_id == company_id,
                    Holiday.holiday_date >= start_d,
                    Holiday.holiday_date <= end_d,
                )
            )
        ).scalars().all()
        legacy_hols_by_date: Dict[date, str] = {h.holiday_date: h.name for h in legacy_h_rows if h.holiday_date}

        # Approved LeaveRequests overlapping [start_d, end_d] (incl. HALF_DAY / FIRST_HALF / SECOND_HALF)
        leaves_by_emp: Dict[uuid.UUID, List[Tuple[date, date, str, str]]] = {}
        for lid, ls, le, lt, dur in (
            await self.db.execute(
                select(
                    LeaveRequest.employee_id,
                    LeaveRequest.start_date,
                    LeaveRequest.end_date,
                    LeaveRequest.leave_type,
                    LeaveRequest.duration_type,
                ).where(
                    LeaveRequest.employee_id.in_(emp_ids),
                    func.upper(LeaveRequest.status) == "APPROVED",
                    LeaveRequest.start_date <= end_d,
                    LeaveRequest.end_date >= start_d,
                )
            )
        ).all():
            leaves_by_emp.setdefault(lid, []).append((ls, le, lt or "Approved Leave", (dur or "FULL_DAY").upper()))

        # Finalized / verified Attendance rows on [start_d, end_d]
        locked_att: set[Tuple[uuid.UUID, date]] = set(
            (
                await self.db.execute(
                    select(Attendance.employee_id, Attendance.date).where(
                        Attendance.company_id == company_id,
                        Attendance.employee_id.in_(emp_ids),
                        Attendance.date >= start_d,
                        Attendance.date <= end_d,
                        or_(Attendance.check_out_time.isnot(None), Attendance.verified == True),
                    )
                )
            ).all()
        )

        # Payroll period lock cache keyed by date
        period_cache: Dict[date, Optional[str]] = {}
        cur = start_d
        while cur <= end_d:
            per = await get_payroll_period_for_attendance_date(self.db, company_id, cur)
            period_cache[cur] = attendance_period_block_reason(per)
            cur += timedelta(days=1)

        return {
            "employees": employees,
            "existing_by_emp_date": existing_by_emp_date,
            "plan_by_id": plan_by_id,
            "assigns_by_emp": assigns_by_emp,
            "shifts_by_id": shifts_by_id,
            "versions_by_shift": versions_by_shift,
            "default_shift": default_shift,
            "policy_map": policy_map,
            "exit_map": exit_map,
            "weekly_off_map": weekly_off_map,
            "company_working_days": company_working_days,
            "hc_rows": hc_rows,
            "legacy_hols_by_date": legacy_hols_by_date,
            "leaves_by_emp": leaves_by_emp,
            "locked_att": locked_att,
            "period_cache": period_cache,
        }

    async def _detect_entry_conflicts(
        self,
        *,
        company_id: uuid.UUID,
        emp: Employee,
        shift_date: date,
        shift_id: Optional[uuid.UUID],
        shift_type_val: str,
        start_t: Optional[time],
        end_t: Optional[time],
        exclude_entry_id: Optional[uuid.UUID],
        plan: Optional[ShiftPlan],
        ctx: Dict[str, Any],
        ignore_duplicate: bool = False,
        extra_planned: Optional[Dict[Tuple[uuid.UUID, date], Tuple[str, Optional[time], Optional[time]]]] = None,
    ) -> List[Dict[str, Any]]:
        conflicts: List[Dict[str, Any]] = []
        is_working = shift_type_val not in {t.value for t in _OFF_SHIFT_TYPES}
        pol = select_policy_for_employee(
            ctx["policy_map"], company_id, branch_id=getattr(emp, "branch_id", None), department_id=getattr(emp, "department_id", None)
        )

        # 0) Employee scheduling eligibility (inactive, suspended, pre-joining, exited R29/R36)
        elig_ok, elig_msg = evaluate_employee_eligibility(
            emp, shift_date, policy=pol, exit_record=ctx["exit_map"].get(emp.id)
        )
        if not elig_ok:
            conflicts.append({"code": "INELIGIBLE_EMPLOYEE", "hard_block": True, "message": elig_msg or "Employee ineligible for scheduling."})

        # 1) Payroll cutoff lock (hard block)
        lock_reason = ctx["period_cache"].get(shift_date)
        if lock_reason is not None:
            conflicts.append({
                "code": lock_reason,
                "hard_block": True,
                "message": f"Attendance/payroll period containing {shift_date.isoformat()} is locked.",
            })

        # 2) Historical finalized attendance (hard block)
        if (emp.id, shift_date) in ctx["locked_att"]:
            conflicts.append({
                "code": "HISTORICAL_ATTENDANCE_LOCKED",
                "hard_block": True,
                "message": f"Finalized/verified attendance already exists on {shift_date.isoformat()}.",
            })

        # 3) Same-date schedule collision (hard block)
        same_day_entries = [
            e
            for e in ctx["existing_by_emp_date"].get((emp.id, shift_date), [])
            if e.id != exclude_entry_id
            and (e.approval_status != EntryApprovalStatus.REJECTED)
        ]
        allow_split = bool((plan and plan.allow_split_shifts) or pol.allow_split_shifts)
        target_sh_obj = ctx["shifts_by_id"].get(shift_id) if shift_id else None
        if allow_split and target_sh_obj is not None and not getattr(target_sh_obj, "split_shift_allowed", False) and not (plan and plan.allow_split_shifts):
            allow_split = False
        for ex in same_day_entries:
            if ex.cancelled_at is not None:
                continue
            ex_plan = ctx["plan_by_id"].get(ex.plan_id)
            is_authoritative_other = (
                ex_plan is not None
                and ex_plan.status in (ShiftPlanStatus.PUBLISHED, ShiftPlanStatus.LOCKED)
                and ex.approval_status == EntryApprovalStatus.APPROVED
            )
            if not allow_split and not ignore_duplicate:
                if is_authoritative_other or (plan and ex.plan_id == plan.id) or ex.approval_status in {EntryApprovalStatus.APPROVED, EntryApprovalStatus.PENDING}:
                    conflicts.append({
                        "code": "DUPLICATE_ROSTER_ENTRY",
                        "hard_block": True,
                        "message": f"An active/pending roster entry already exists on {shift_date.isoformat()}.",
                    })
                    break
            elif allow_split and is_working and start_t and end_t and ex.start_time and ex.end_time:
                if _intervals_overlap_same_day(start_t, end_t, ex.start_time, ex.end_time):
                    conflicts.append({
                        "code": "INTRA_DAY_TIME_OVERLAP",
                        "hard_block": True,
                        "message": f"Split-shift window overlaps existing entry ({ex.start_time.strftime('%H:%M')}-{ex.end_time.strftime('%H:%M')}).",
                    })
                    break
                # Check minimum gap between split shifts if configured
                gap_req = int(pol.min_split_gap_minutes or 0)
                if gap_req > 0:
                    s1_m, e1_m = start_t.hour * 60 + start_t.minute, end_t.hour * 60 + end_t.minute
                    s2_m, e2_m = ex.start_time.hour * 60 + ex.start_time.minute, ex.end_time.hour * 60 + ex.end_time.minute
                    if e1_m > s1_m and e2_m > s2_m:
                        gap = (s1_m - e2_m) if s1_m >= e2_m else (s2_m - e1_m)
                        if gap < gap_req:
                            conflicts.append({
                                "code": "SPLIT_SHIFT_GAP_TOO_SMALL",
                                "hard_block": True,
                                "message": f"Split shift gap ({gap}m) is below required minimum {gap_req}m.",
                            })
                            break

        # 4) Cross-midnight overlap with previous day (shift_date - 1) & next day (shift_date + 1)
        if is_working and start_t and end_t:
            new_start_min = start_t.hour * 60 + start_t.minute
            new_overnight_end_min = (end_t.hour * 60 + end_t.minute) if end_t < start_t else None

            # Prev day roster or assignment overnight tail bleeding into shift_date
            prev_day = shift_date - timedelta(days=1)
            prev_entries = [
                e for e in ctx["existing_by_emp_date"].get((emp.id, prev_day), [])
                if e.approval_status != EntryApprovalStatus.REJECTED
            ]
            prev_checked = False
            for pe in prev_entries:
                pe_type = pe.shift_type.value if isinstance(pe.shift_type, ShiftType) else str(pe.shift_type)
                if pe_type in {t.value for t in _OFF_SHIFT_TYPES}:
                    prev_checked = True
                    continue
                ps, pe_t = pe.start_time, pe.end_time
                if (ps is None or pe_t is None) and pe.shift_id and pe.shift_id in ctx["shifts_by_id"]:
                    rs = ctx["shifts_by_id"][pe.shift_id]
                    ps, pe_t = _to_time_or_none(rs.start_time), _to_time_or_none(rs.end_time)
                if ps and pe_t and pe_t < ps:
                    tail_min = pe_t.hour * 60 + pe_t.minute
                    if new_start_min < tail_min:
                        conflicts.append({
                            "code": "OVERNIGHT_OVERLAP_CONFLICT",
                            "hard_block": True,
                            "message": f"Previous day ({prev_day.isoformat()}) overnight shift ends at {pe_t.strftime('%H:%M')}, overlapping start {start_t.strftime('%H:%M')}.",
                        })
                prev_checked = True
            if not prev_checked and extra_planned and (emp.id, prev_day) in extra_planned:
                bt, bs, be = extra_planned[(emp.id, prev_day)]
                if bt not in {t.value for t in _OFF_SHIFT_TYPES} and bs and be and be < bs:
                    if new_start_min < (be.hour * 60 + be.minute):
                        conflicts.append({
                            "code": "OVERNIGHT_OVERLAP_CONFLICT",
                            "hard_block": True,
                            "message": f"Batch previous day ({prev_day.isoformat()}) overnight shift ends at {be.strftime('%H:%M')}, overlapping start {start_t.strftime('%H:%M')}.",
                        })
                        prev_checked = True
            if not prev_checked:
                prev_assign = next(
                    (
                        a for a in ctx["assigns_by_emp"].get(emp.id, [])
                        if a.effective_from <= prev_day and (a.effective_to is None or a.effective_to >= prev_day)
                    ),
                    None,
                )
                prev_shift = (
                    ctx["shifts_by_id"].get(prev_assign.shift_id)
                    if prev_assign
                    else (ctx["shifts_by_id"].get(emp.shift_id) if emp.shift_id else ctx["default_shift"])
                )
                if prev_shift and prev_shift.is_overnight and prev_day.strftime("%a") in _normalize_working_days(prev_shift.working_days):
                    pe_t = _to_time_or_none(prev_shift.end_time)
                    if pe_t and new_start_min < (pe_t.hour * 60 + pe_t.minute):
                        conflicts.append({
                            "code": "OVERNIGHT_OVERLAP_CONFLICT",
                            "hard_block": True,
                            "message": f"Assigned overnight shift '{prev_shift.name}' active on {prev_day.isoformat()} ends at {pe_t.strftime('%H:%M')}, overlapping start {start_t.strftime('%H:%M')}.",
                        })

            # Next day check if new entry is overnight
            if new_overnight_end_min is not None:
                next_day = shift_date + timedelta(days=1)
                next_entries = [
                    e for e in ctx["existing_by_emp_date"].get((emp.id, next_day), [])
                    if e.approval_status != EntryApprovalStatus.REJECTED
                ]
                next_checked = False
                for ne in next_entries:
                    ne_type = ne.shift_type.value if isinstance(ne.shift_type, ShiftType) else str(ne.shift_type)
                    if ne_type in {t.value for t in _OFF_SHIFT_TYPES}:
                        next_checked = True
                        continue
                    ns = ne.start_time
                    if ns is None and ne.shift_id and ne.shift_id in ctx["shifts_by_id"]:
                        ns = _to_time_or_none(ctx["shifts_by_id"][ne.shift_id].start_time)
                    if ns and (ns.hour * 60 + ns.minute) < new_overnight_end_min:
                        conflicts.append({
                            "code": "OVERNIGHT_OVERLAP_CONFLICT",
                            "hard_block": True,
                            "message": f"Overnight shift end ({end_t.strftime('%H:%M')}) overlaps next day ({next_day.isoformat()}) roster starting at {ns.strftime('%H:%M')}.",
                        })
                    next_checked = True
                if not next_checked and extra_planned and (emp.id, next_day) in extra_planned:
                    nt, ns, _ = extra_planned[(emp.id, next_day)]
                    if nt not in {t.value for t in _OFF_SHIFT_TYPES} and ns and (ns.hour * 60 + ns.minute) < new_overnight_end_min:
                        conflicts.append({
                            "code": "OVERNIGHT_OVERLAP_CONFLICT",
                            "hard_block": True,
                            "message": f"Overnight shift end ({end_t.strftime('%H:%M')}) overlaps next day batch shift starting at {ns.strftime('%H:%M')}.",
                        })

        # 5) Mandatory Holiday, Weekly Off, Approved Leave conflicts (overridable with reason)
        if is_working:
            hol_hit: Optional[str] = None
            for h in ctx["hc_rows"]:
                if not _is_holiday_applicable_to_employee(h, emp):
                    continue
                eff_h = (
                    project_holiday_date(h.holiday_date, shift_date.year)
                    if (h.is_recurring and h.holiday_date.year <= shift_date.year)
                    else h.holiday_date
                )
                if eff_h == shift_date:
                    hol_hit = h.holiday_name
                    break
            if hol_hit is None and shift_date in ctx["legacy_hols_by_date"]:
                hol_hit = ctx["legacy_hols_by_date"][shift_date]
            if hol_hit:
                conflicts.append({
                    "code": "HOLIDAY_CONFLICT",
                    "hard_block": False,
                    "message": f"{shift_date.isoformat()} is mandatory holiday '{hol_hit}'. Pass override_conflict=true with override_reason to schedule holiday work.",
                })

            for ls, le, ltype, dur in ctx["leaves_by_emp"].get(emp.id, []):
                if ls <= shift_date <= le:
                    is_half = dur in {"HALF_DAY", "FIRST_HALF", "SECOND_HALF"}
                    # Half-day leave allows partial afternoon/morning shift scheduling only when non-overlapping!
                    conflicts.append({
                        "code": "APPROVED_HALF_DAY_LEAVE_CONFLICT" if is_half else "APPROVED_LEAVE_CONFLICT",
                        "hard_block": bool(pol.leave_conflict_mode == "BLOCK" and not is_half and not ignore_duplicate),
                        "message": f"Employee has approved {dur.lower().replace('_', ' ')} leave ({ltype}) on {shift_date.isoformat()}.",
                    })
                    break

            target_shift = ctx["shifts_by_id"].get(shift_id) if shift_id else None
            if target_shift is None:
                eff_assign = next(
                    (
                        a for a in ctx["assigns_by_emp"].get(emp.id, [])
                        if a.effective_from <= shift_date and (a.effective_to is None or a.effective_to >= shift_date)
                    ),
                    None,
                )
                target_shift = (
                    ctx["shifts_by_id"].get(eff_assign.shift_id)
                    if eff_assign
                    else (ctx["shifts_by_id"].get(emp.shift_id) if emp.shift_id else ctx["default_shift"])
                )
            ws_list = ctx["weekly_off_map"].get(emp.id, [])
            is_wo_day = False
            for ws in ws_list:
                if ws.effective_from <= shift_date and (ws.effective_to is None or ws.effective_to >= shift_date):
                    is_wo_day = evaluate_weekly_off_schedule(ws, shift_date)
                    break
            else:
                if pol.policy_id is not None and pol.default_weekly_off_days is not None:
                    is_wo_day = shift_date.weekday() in pol.default_weekly_off_days
                elif target_shift is not None and target_shift.working_days:
                    is_wo_day = shift_date.strftime("%a") not in _normalize_working_days(target_shift.working_days)
                elif ctx["company_working_days"]:
                    is_wo_day = shift_date.strftime("%a") not in ctx["company_working_days"]
            if is_wo_day:
                conflicts.append({
                    "code": "WEEKLY_OFF_CONFLICT",
                    "hard_block": False,
                    "message": f"{shift_date.isoformat()} ({shift_date.strftime('%a')}) is a weekly off day for this employee/shift.",
                })

        return conflicts

    async def get_dashboard_summary(
        self,
        company_id: uuid.UUID,
        *,
        target_date: Optional[date] = None,
        allowed_employee_ids: Optional[set[uuid.UUID]] = None,
    ) -> Dict[str, Any]:
        """Compute aggregate roster dashboard metrics directly from DB independent of pagination (R11)."""
        tz = await get_company_tz(self.db, str(company_id))
        ref_date = target_date or company_today(tz)
        if allowed_employee_ids is not None and not allowed_employee_ids:
            return {
                "date": ref_date.isoformat(),
                "total_employees": 0,
                "assigned_employees": 0,
                "unassigned_employees": 0,
                "published_schedules": 0,
                "draft_plans": 0,
                "pending_changes": 0,
                "pending_swaps": 0,
                "pending_roster_entries": 0,
            }

        emp_conds = [
            Employee.company_id == company_id,
            Employee.is_deleted == False,
            Employee.is_active == True,
            Employee.joining_date <= ref_date,
        ]
        if allowed_employee_ids is not None:
            emp_conds.append(Employee.id.in_(list(allowed_employee_ids)))
        emp_rows = list((await self.db.execute(select(Employee).where(and_(*emp_conds)))).scalars().all())
        exit_map = await load_active_exit_map(self.db, company_id, [e.id for e in emp_rows])
        eligible_emps = [e for e in emp_rows if evaluate_employee_eligibility(e, ref_date, exit_record=exit_map.get(e.id))[0]]
        total_employees = len(eligible_emps)
        eligible_ids = [e.id for e in eligible_emps]

        assigned_set: set[uuid.UUID] = set()
        if eligible_ids:
            from app.attendance.services.shift_service import ShiftService
            resolved = await ShiftService(self.db).resolve_for_employees_date(company_id, eligible_emps, ref_date)
            for eid, rs in resolved.items():
                if not getattr(rs, "is_unassigned", False) and rs.source != "unassigned":
                    assigned_set.add(eid)

        published_plans = (
            await self.db.execute(
                select(func.count(ShiftPlan.id)).where(
                    ShiftPlan.company_id == company_id,
                    cast(ShiftPlan.status, String).in_([ShiftPlanStatus.PUBLISHED.value, ShiftPlanStatus.LOCKED.value]),
                )
            )
        ).scalar() or 0
        draft_plans = (
            await self.db.execute(
                select(func.count(ShiftPlan.id)).where(
                    ShiftPlan.company_id == company_id,
                    cast(ShiftPlan.status, String).in_([ShiftPlanStatus.DRAFT.value, ShiftPlanStatus.SUBMITTED.value, ShiftPlanStatus.REVISED.value]),
                )
            )
        ).scalar() or 0

        chg_conds = [ShiftChangeRequest.company_id == company_id, ShiftChangeRequest.status == "PENDING"]
        swap_conds = [ShiftSwapRequest.company_id == company_id, ShiftSwapRequest.status.in_(["PENDING_PEER", "PENDING_APPROVAL"])]
        entry_pend_conds = [
            ShiftPlanEntry.company_id == company_id,
            ShiftPlanEntry.cancelled_at.is_(None),
            cast(ShiftPlanEntry.approval_status, String) == EntryApprovalStatus.PENDING.value,
        ]
        if allowed_employee_ids is not None:
            id_list = list(allowed_employee_ids)
            chg_conds.append(ShiftChangeRequest.employee_id.in_(id_list))
            swap_conds.append(or_(ShiftSwapRequest.requester_employee_id.in_(id_list), ShiftSwapRequest.target_employee_id.in_(id_list)))
            entry_pend_conds.append(ShiftPlanEntry.employee_id.in_(id_list))

        pending_changes = (await self.db.execute(select(func.count(ShiftChangeRequest.id)).where(and_(*chg_conds)))).scalar() or 0
        pending_swaps = (await self.db.execute(select(func.count(ShiftSwapRequest.id)).where(and_(*swap_conds)))).scalar() or 0
        pending_entries = (await self.db.execute(select(func.count(ShiftPlanEntry.id)).where(and_(*entry_pend_conds)))).scalar() or 0

        return {
            "date": ref_date.isoformat(),
            "total_employees": total_employees,
            "assigned_employees": len(assigned_set),
            "unassigned_employees": max(0, total_employees - len(assigned_set)),
            "published_schedules": int(published_plans),
            "draft_plans": int(draft_plans),
            "pending_changes": int(pending_changes),
            "pending_swaps": int(pending_swaps),
            "pending_roster_entries": int(pending_entries),
            "pending_total": int(pending_changes) + int(pending_swaps) + int(pending_entries),
        }

    def _enforce_conflicts(self, conflicts: List[Dict[str, Any]], *, override_conflict: bool) -> None:
        if not conflicts:
            return
        blocking = [c for c in conflicts if c["hard_block"] or not override_conflict]
        if blocking:
            raise AppException(message=blocking[0]["message"], status_code=409)

    def _apply_entry_snapshot_metadata(
        self,
        entry: ShiftPlanEntry,
        shift_obj: Optional[Shift],
        tz: Any,
        versions: List[ShiftVersion],
    ) -> None:
        chosen_ver: Optional[ShiftVersion] = None
        for v in versions:
            if v.effective_from <= entry.shift_date and (v.effective_to is None or v.effective_to >= entry.shift_date):
                chosen_ver = v
                break
        if chosen_ver is not None:
            entry.shift_version_id = chosen_ver.id
            entry.shift_code = chosen_ver.code
            entry.shift_name = chosen_ver.name
            entry.night_premium_percent = chosen_ver.night_premium_percent
        elif shift_obj is not None:
            entry.shift_code = shift_obj.code
            entry.shift_name = shift_obj.name
            entry.night_premium_percent = shift_obj.night_premium_percent

        if entry.shift_type not in _OFF_SHIFT_TYPES and entry.start_time and entry.end_time:
            s_u, e_u, gross_m, is_on = RosterComplianceEngine.compute_interval_utc(
                entry.shift_date, entry.start_time, entry.end_time, tz
            )
            entry.effective_start_utc = s_u
            entry.effective_end_utc = e_u
            entry.is_overnight = is_on
            entry.scheduled_gross_minutes = gross_m
            entry.scheduled_net_minutes = max(0, gross_m - int(entry.break_duration_minutes or 0))
        entry.is_weekly_off = entry.shift_type in (ShiftType.OFF, ShiftType.WEEKLY_OFF)
        entry.is_holiday = entry.shift_type == ShiftType.HOLIDAY

    async def _add_revision_async(
        self,
        *,
        company_id: uuid.UUID,
        plan_id: uuid.UUID,
        action: str,
        actor_id: Optional[uuid.UUID],
        entry_id: Optional[uuid.UUID] = None,
        employee_id: Optional[uuid.UUID] = None,
        affected_employee_ids: Optional[List[str]] = None,
        approval_by: Optional[uuid.UUID] = None,
        approved_at: Optional[datetime] = None,
        reason: Optional[str] = None,
        previous_state: Optional[Dict[str, Any]] = None,
        new_state: Optional[Dict[str, Any]] = None,
    ) -> None:
        max_rev = (
            await self.db.execute(
                select(func.coalesce(func.max(ShiftPlanRevision.revision_number), 0)).where(
                    ShiftPlanRevision.company_id == company_id,
                    ShiftPlanRevision.plan_id == plan_id,
                )
            )
        ).scalar() or 0
        next_rev = int(max_rev) + 1
        self.db.add(
            ShiftPlanRevision(
                company_id=company_id,
                plan_id=plan_id,
                entry_id=entry_id,
                employee_id=employee_id,
                affected_employee_ids=affected_employee_ids,
                revision_number=next_rev,
                action=action,
                actor_id=actor_id,
                approval_by=approval_by,
                approved_at=approved_at,
                correlation_id=get_current_correlation_id(),
                request_id=get_current_request_id(),
                reason=reason,
                previous_data=previous_state,
                new_data=new_state,
            )
        )

    def _add_revision(
        self,
        *,
        company_id: uuid.UUID,
        plan_id: uuid.UUID,
        action: str,
        actor_id: Optional[uuid.UUID],
        entry_id: Optional[uuid.UUID] = None,
        employee_id: Optional[uuid.UUID] = None,
        reason: Optional[str] = None,
        previous_state: Optional[Dict[str, Any]] = None,
        new_state: Optional[Dict[str, Any]] = None,
        revision_number: int = 1,
    ) -> None:
        self.db.add(
            ShiftPlanRevision(
                company_id=company_id,
                plan_id=plan_id,
                entry_id=entry_id,
                employee_id=employee_id,
                revision_number=revision_number,
                action=action,
                actor_id=actor_id,
                correlation_id=get_current_correlation_id(),
                request_id=get_current_request_id(),
                reason=reason,
                previous_data=previous_state,
                new_data=new_state,
            )
        )

    def _entry_snapshot(self, e: ShiftPlanEntry) -> Dict[str, Any]:
        return {
            "shift_date": e.shift_date.isoformat(),
            "shift_type": e.shift_type.value if isinstance(e.shift_type, ShiftType) else str(e.shift_type),
            "shift_id": str(e.shift_id) if e.shift_id else None,
            "start_time": e.start_time.strftime("%H:%M") if e.start_time else None,
            "end_time": e.end_time.strftime("%H:%M") if e.end_time else None,
            "approval_status": e.approval_status.value if isinstance(e.approval_status, EntryApprovalStatus) else str(e.approval_status),
            "is_published_active": bool(e.is_published_active),
            "is_override": bool(e.is_override),
            "override_reason": e.override_reason,
            "version": int(e.version or 1),
        }

    def _serialize_plan(self, p: ShiftPlan, stats: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
        return {
            "id": str(p.id),
            "name": p.ai_optimization_notes if getattr(p, "ai_optimization_notes", None) else f"{p.plan_type} ({p.period_start.isoformat()}..{p.period_end.isoformat()})",
            "department": p.department,
            "plan_type": p.plan_type,
            "period_start": p.period_start.isoformat(),
            "period_end": p.period_end.isoformat(),
            "source": p.source.value if hasattr(p.source, "value") else str(p.source),
            "status": p.status.value if hasattr(p.status, "value") else str(p.status),
            "version": int(getattr(p, "version", 1) or 1),
            "allow_split_shifts": bool(getattr(p, "allow_split_shifts", False)),
            "counts": stats or {"total": 0, "approved": 0, "pending": 0, "rejected": 0},
            "published_by": str(p.published_by) if getattr(p, "published_by", None) else None,
            "published_at": p.published_at.isoformat() if getattr(p, "published_at", None) else None,
            "archived_at": p.archived_at.isoformat() if getattr(p, "archived_at", None) else None,
            "created_at": p.created_at.isoformat() if p.created_at else None,
        }

    def _serialize_entry(
        self,
        entry: ShiftPlanEntry,
        emp: Optional[Employee],
        shift_obj: Optional[Shift],
        plan: Optional[ShiftPlan],
        *,
        manager_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        st_val = entry.shift_type.value if isinstance(entry.shift_type, ShiftType) else str(entry.shift_type)
        app_val = (
            entry.approval_status.value
            if isinstance(entry.approval_status, EntryApprovalStatus)
            else str(entry.approval_status)
        )
        plan_st_val = (
            plan.status.value
            if plan and isinstance(plan.status, ShiftPlanStatus)
            else (str(plan.status) if plan else None)
        )
        is_off = st_val in {t.value for t in _OFF_SHIFT_TYPES}
        brk_mins = (
            entry.break_duration_minutes
            if entry.break_duration_minutes is not None
            else (int(shift_obj.break_duration_minutes or 0) if shift_obj else 0)
        )
        return {
            "id": str(entry.id),
            "plan_id": str(entry.plan_id),
            "plan_status": plan_st_val,
            "employee_id": str(entry.employee_id),
            "employee_code": emp.employee_id if emp else "",
            "employee_name": f"{emp.first_name} {emp.last_name}".strip() if emp else "",
            "department": emp.department if emp else "",
            "designation": emp.designation if emp else "",
            "shift_date": entry.shift_date.isoformat(),
            "date": entry.shift_date.isoformat(),
            "shift": shift_obj.name if shift_obj else st_val,
            "shift_type": st_val,
            "shift_id": str(entry.shift_id) if entry.shift_id else None,
            "start_time": _format_time_or_none(entry.start_time),
            "end_time": _format_time_or_none(entry.end_time),
            "working_hours": _calc_working_hours(entry.start_time, entry.end_time, brk_mins) if not is_off else 0.0,
            "break_duration_minutes": brk_mins,
            "break_time": round(brk_mins / 60.0, 2),
            "work_location": entry.work_location,
            "location": entry.work_location,
            "manager": manager_name,
            "is_off": is_off,
            "status": app_val.title(),
            "approval_status": app_val,
            "is_published_active": bool(entry.is_published_active),
            "is_override": bool(entry.is_override),
            "override_reason": entry.override_reason,
            "version": int(getattr(entry, "version", 1) or 1),
            "notes": entry.notes,
            "created_at": entry.created_at.isoformat() if getattr(entry, "created_at", None) else None,
            "updated_at": entry.updated_at.isoformat() if getattr(entry, "updated_at", None) else None,
        }

    async def _assert_manager_owns_employee(
        self, company_id: uuid.UUID, manager_user_id: uuid.UUID, target_emp: Employee
    ) -> None:
        await assert_manager_team_scope(
            self.db,
            company_id,
            {"sub": str(manager_user_id), "role": RoleEnum.MANAGER.value},
            target_emp.id,
        )

    async def _notify_roster_users(
        self,
        *,
        company_id: uuid.UUID,
        recipient_ids: List[uuid.UUID],
        actor_id: Optional[uuid.UUID],
        notif_type: str,
        title: str,
        body: str,
        dedupe_key: Optional[str] = None,
        entity_type: Optional[str] = None,
        entity_id: Optional[str] = None,
    ) -> None:
        try:
            if dedupe_key:
                await enqueue_roster_notification(
                    self.db,
                    company_id=company_id,
                    event_type=notif_type,
                    dedupe_key=dedupe_key,
                    recipient_user_ids=recipient_ids,
                    title=title,
                    body=body,
                    link="/attendance/rosters",
                    category="attendance",
                    entity_type=entity_type,
                    entity_id=entity_id,
                    actor_id=actor_id,
                )
            from app.services import notification_service
            await notification_service.notify(
                self.db,
                company_id=company_id,
                recipient_ids=recipient_ids,
                type=notif_type,
                category="attendance",
                module="rosters",
                title=title,
                body=body,
                link="/attendance/rosters",
                actor_id=actor_id,
                dedupe_key=dedupe_key,
            )
        except Exception as exc:
            logger.warning("Roster notification skipped: %s", exc)

    async def _invalidate_cache_safe(self, company_id: uuid.UUID) -> None:
        try:
            await invalidate_shifts_cache(company_id)
        except Exception:
            pass
