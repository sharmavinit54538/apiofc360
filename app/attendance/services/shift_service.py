"""Authoritative Cross-Module Attendance Schedule & Calculation Engine.

Single source of truth shared by:
- Face & Manual Attendance check-in / check-out / breaks
- Employee & Team schedules (/shifts/me/schedule, /face/me, /attendance/*)
- Attendance Analytics & AI Attendance Monitor
- Leave working-day calculation, Payroll sync & Timesheet validation

Configurable Conflict-Resolution Precedence (R01, R02, R03, R05, R06, R08, R10, R12, R15, R21-R24):
1. Finalized Historical Attendance snapshot (preserved verbatim so future shift/roster edits
   never alter finalized attendance/payroll).
2. Mandatory Applicable Holiday (`HolidayCalendar`, non-archived, `is_optional=False`) vs
   Approved Holiday-Working Override (`PUBLISHED`/`LOCKED` + `APPROVED` `ShiftPlanEntry` with
   `is_override=True` and a working `shift_type`).
3. Approved Leave (`LeaveRequest` with `status='APPROVED'`) supporting FULL_DAY, HALF_DAY,
   FIRST_HALF and SECOND_HALF.
4. Approved Optional Holiday Selection (`EmployeeOptionalHolidaySelection` `status='APPROVED'`).
5. Configurable Shift Resolution (`RosterPolicy.shift_resolution_precedence`):
   PUBLISHED_ROSTER -> TEMPORARY_ASSIGNMENT -> EMPLOYEE_SHIFT -> DEPARTMENT_DEFAULT ->
   LOCATION_DEFAULT -> ORGANIZATION_DEFAULT (or explicit CompanySettings office timing).
   Never silently invents a synthetic shift if no shift/schedule is configured (`source='unassigned'`).
6. Configurable Weekly Off resolution:
   `EmployeeWeeklyOffSchedule` (FIXED / ALTERNATING_WEEKS / ROTATING_CYCLE) ->
   `RosterPolicy.default_weekly_off_days` -> active `ShiftVersion.working_days` ->
   `CompanySettings.working_days`.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.models.attendance import Attendance, AttendanceState
from app.attendance.models.office_location import OfficeLocation
from app.attendance.services.roster_compliance_service import (
    EffectiveRosterPolicy,
    evaluate_weekly_off_schedule,
    preload_roster_policies,
    select_policy_for_employee,
)
from app.attendance.utils.time_parse import InvalidTimeFormatError, parse_time_str
from app.attendance.utils.timezone import (
    _safe_zoneinfo,
    checkin_window_start,
    checkout_window_end,
    combine_local,
    company_today,
    elapsed_seconds,
    get_company_tz,
    get_employee_tz,
    is_time_in_window,
    shift_end_datetime,
    shift_start_datetime,
    to_company_local,
    to_utc,
)
from app.models.calendar.holiday import EmployeeOptionalHolidaySelection, HolidayCalendar
from app.models.company import Branch
from app.models.employee import Employee
from app.models.onboarding import CompanySettings
from app.models.roster_domain import DEFAULT_SHIFT_PRECEDENCE, EmployeeWeeklyOffSchedule
from app.models.shift import EmployeeShiftAssignment, Shift, ShiftVersion
from app.models.shift_plan import EntryApprovalStatus, ShiftPlan, ShiftPlanEntry, ShiftPlanStatus, ShiftType
from app.services.calendar_service import _is_holiday_applicable_to_employee, project_holiday_date

logger = logging.getLogger(__name__)

DEFAULT_GRACE_PERIOD_MINS = 15
DEFAULT_BREAK_MINUTES = 60
DEFAULT_WORKING_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri"]
_BATCH_CHUNK_SIZE = 5000

ShiftSource = Literal[
    "roster",
    "temporary_assignment",
    "assignment",
    "company_shifts",
    "department_default",
    "location_default",
    "company_default",
    "company_settings",
    "unassigned",
    "historical_attendance",
]
OffReason = Literal["roster_off", "weekly_off", "holiday", "leave"]
_ROSTER_OFF_TYPES = {ShiftType.OFF, ShiftType.WEEKLY_OFF, ShiftType.HOLIDAY, ShiftType.LEAVE}

_DAY_NORMALIZE = {
    "mon": "Mon",
    "monday": "Mon",
    "tue": "Tue",
    "tuesday": "Tue",
    "wed": "Wed",
    "wednesday": "Wed",
    "thu": "Thu",
    "thursday": "Thu",
    "fri": "Fri",
    "friday": "Fri",
    "sat": "Sat",
    "saturday": "Sat",
    "sun": "Sun",
    "sunday": "Sun",
}
_WEEKDAY_ABBR = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _normalize_working_days(raw: Any, fallback: Optional[List[str]] = None) -> List[str]:
    if not raw or not isinstance(raw, (list, tuple)):
        return list(fallback) if fallback is not None else []
    normalized: List[str] = []
    for item in raw:
        key = str(item or "").strip().lower()
        if key in _DAY_NORMALIZE:
            val = _DAY_NORMALIZE[key]
            if val not in normalized:
                normalized.append(val)
    return normalized or (list(fallback) if fallback is not None else [])


def _chunked(seq: Sequence[uuid.UUID], size: int = _BATCH_CHUNK_SIZE):
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


@dataclass(frozen=True)
class ResolvedShift:
    """Fully resolved shift for a specific business date."""

    shift_id: uuid.UUID | None
    shift_name: str
    source: ShiftSource
    business_date: date
    start_dt: datetime
    end_dt: datetime
    is_overnight: bool
    grace_period_mins: int
    break_duration_mins: int
    scheduled_gross_hours: float
    scheduled_net_hours: float
    is_off: bool
    off_reason: OffReason | None
    is_holiday: bool
    holiday_name: str | None
    night_shift: bool
    night_premium_percent: Decimal
    working_days: List[str]
    is_holiday_work_override: bool = False
    is_optional_holiday: bool = False
    shift_version: int | None = None
    shift_version_id: uuid.UUID | None = None
    shift_code: str | None = None
    work_location: str | None = None
    night_premium_fixed_paise: int = 0
    is_unassigned: bool = False
    leave_duration_type: str | None = None


@dataclass(frozen=True)
class CheckinEval:
    is_late: bool
    late_minutes: int
    is_off_day_work: bool
    is_holiday_work: bool


@dataclass(frozen=True)
class CheckoutEval:
    working_hours: float
    is_early_checkout: bool
    early_minutes: int
    overtime_hours: float
    computed_overtime_hours: float = 0.0


@dataclass(frozen=True)
class _EffectiveShiftConfig:
    shift_id: uuid.UUID
    shift_version_id: uuid.UUID | None
    code: str | None
    name: str
    start_time: time
    end_time: time
    is_overnight: bool
    grace_period_minutes: int
    break_duration_minutes: int
    is_night_shift: bool
    night_premium_percent: Decimal
    night_premium_fixed_paise: int
    working_days: List[str]
    version_number: int | None


class ShiftService:
    """Authoritative shift resolution and attendance evaluation engine."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def resolve_for_date(
        self,
        employee: Employee,
        business_date: date,
        tz: ZoneInfo | None = None,
        *,
        respect_finalized_attendance: bool = True,
    ) -> ResolvedShift:
        """Resolve authoritative shift for one employee and one business date."""
        results = await self.resolve_range(
            employee,
            business_date,
            business_date,
            tz,
            respect_finalized_attendance=respect_finalized_attendance,
        )
        return results[0]

    async def resolve_range(
        self,
        employee: Employee,
        start_date: date,
        end_date: date,
        tz: ZoneInfo | None = None,
        *,
        respect_finalized_attendance: bool = True,
    ) -> List[ResolvedShift]:
        """Resolve shift schedules across a date range cleanly."""
        if end_date < start_date:
            start_date, end_date = end_date, start_date

        by_emp = await self.resolve_for_employees_range(
            employee.company_id,
            [employee],
            start_date,
            end_date,
            tz_override=tz,
            respect_finalized_attendance=respect_finalized_attendance,
        )
        return by_emp.get(employee.id, [])

    async def resolve_for_employees_date(
        self,
        company_id: uuid.UUID | None,
        employees: List[Employee],
        business_date: date,
        tz_override: ZoneInfo | None = None,
        *,
        respect_finalized_attendance: bool = True,
    ) -> Dict[uuid.UUID, ResolvedShift]:
        """Bulk authoritative shift resolution for many employees on one date (zero N+1)."""
        by_emp = await self.resolve_for_employees_range(
            company_id,
            employees,
            business_date,
            business_date,
            tz_override=tz_override,
            respect_finalized_attendance=respect_finalized_attendance,
        )
        return {emp_id: items[0] for emp_id, items in by_emp.items() if items}

    async def resolve_for_employees_range(
        self,
        company_id: uuid.UUID | None,
        employees: List[Employee],
        start_date: date,
        end_date: date,
        tz_override: ZoneInfo | None = None,
        *,
        respect_finalized_attendance: bool = True,
    ) -> Dict[uuid.UUID, List[ResolvedShift]]:
        """Bulk authoritative shift resolver across multiple employees and dates (batched O(1) queries)."""
        if not employees:
            return {}
        if end_date < start_date:
            start_date, end_date = end_date, start_date

        cid = company_id or employees[0].company_id
        emp_ids = [e.id for e in employees]

        company_tz = tz_override or (await get_company_tz(self.db, str(cid)) if cid else ZoneInfo("Asia/Kolkata"))
        tz_by_emp: Dict[uuid.UUID, ZoneInfo] = {}
        if tz_override is not None:
            tz_by_emp = {e.id: tz_override for e in employees}
        else:
            # Batch preload location & branch timezones once (eliminates N+1 up to 100k employees!)
            loc_tz_map: Dict[str, ZoneInfo] = {}
            branch_tz_by_id: Dict[uuid.UUID, ZoneInfo] = {}
            branch_tz_by_name: Dict[str, ZoneInfo] = {}
            if cid:
                try:
                    async with self.db.begin_nested():
                        for loc_name, loc_branch, loc_tz in (
                            await self.db.execute(
                                select(OfficeLocation.name, OfficeLocation.branch, OfficeLocation.timezone).where(
                                    OfficeLocation.company_id == cid,
                                    OfficeLocation.is_active == True,  # noqa: E712
                                    OfficeLocation.timezone.is_not(None),
                                )
                            )
                        ).all():
                            parsed = _safe_zoneinfo(loc_tz, label=f"loc:{loc_name}")
                            if parsed is not None:
                                if loc_name:
                                    loc_tz_map.setdefault(loc_name.strip().lower(), parsed)
                                if loc_branch:
                                    loc_tz_map.setdefault(loc_branch.strip().lower(), parsed)
                except Exception:
                    pass
                try:
                    async with self.db.begin_nested():
                        for br_id, br_name, br_code, br_tz in (
                            await self.db.execute(
                                select(Branch.id, Branch.name, Branch.code, Branch.timezone).where(
                                    Branch.company_id == cid,
                                    Branch.is_active == True,  # noqa: E712
                                    Branch.timezone.is_not(None),
                                )
                            )
                        ).all():
                            parsed = _safe_zoneinfo(br_tz, label=f"branch:{br_name}")
                            if parsed is not None:
                                branch_tz_by_id[br_id] = parsed
                                if br_name:
                                    branch_tz_by_name.setdefault(br_name.strip().lower(), parsed)
                                if br_code:
                                    branch_tz_by_name.setdefault(br_code.strip().lower(), parsed)
                except Exception:
                    pass

            for e in employees:
                resolved_tz: ZoneInfo | None = None
                e_tz_str = (getattr(e, "timezone", None) or "").strip()
                if e_tz_str:
                    resolved_tz = _safe_zoneinfo(e_tz_str, label=f"employee:{e.id}")
                if resolved_tz is None:
                    wl = (getattr(e, "work_location", None) or "").strip().lower()
                    if wl:
                        resolved_tz = loc_tz_map.get(wl)
                if resolved_tz is None:
                    if getattr(e, "branch_id", None) in branch_tz_by_id:
                        resolved_tz = branch_tz_by_id[e.branch_id]
                    else:
                        br_s = (getattr(e, "branch", None) or "").strip().lower()
                        if br_s:
                            resolved_tz = branch_tz_by_name.get(br_s)
                tz_by_emp[e.id] = resolved_tz or company_tz

        # 0. Policy & Weekly Off Schedules
        policy_map: Dict[Tuple[Optional[uuid.UUID], Optional[uuid.UUID]], EffectiveRosterPolicy] = {}
        weekly_off_by_emp: Dict[uuid.UUID, List[EmployeeWeeklyOffSchedule]] = {}
        if cid:
            try:
                async with self.db.begin_nested():
                    policy_map = await preload_roster_policies(self.db, cid)
            except Exception:
                pass
            try:
                async with self.db.begin_nested():
                    for id_chunk in _chunked(emp_ids):
                        ws_rows = (
                            await self.db.execute(
                                select(EmployeeWeeklyOffSchedule)
                                .where(
                                    EmployeeWeeklyOffSchedule.company_id == cid,
                                    EmployeeWeeklyOffSchedule.employee_id.in_(id_chunk),
                                    EmployeeWeeklyOffSchedule.is_active == True,  # noqa: E712
                                    EmployeeWeeklyOffSchedule.effective_from <= end_date,
                                    or_(
                                        EmployeeWeeklyOffSchedule.effective_to.is_(None),
                                        EmployeeWeeklyOffSchedule.effective_to >= start_date,
                                    ),
                                )
                                .order_by(EmployeeWeeklyOffSchedule.effective_from.desc())
                            )
                        ).scalars().all()
                        for ws in ws_rows:
                            weekly_off_by_emp.setdefault(ws.employee_id, []).append(ws)
            except Exception:
                pass

        # 1. Roster entries (PUBLISHED or LOCKED + APPROVED, non-cancelled)
        roster_by_emp_date: Dict[Tuple[uuid.UUID, date], ShiftPlanEntry] = {}
        if cid:
            for id_chunk in _chunked(emp_ids):
                roster_stmt = (
                    select(ShiftPlanEntry)
                    .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                    .where(
                        and_(
                            ShiftPlanEntry.company_id == cid,
                            ShiftPlan.company_id == cid,
                            ShiftPlanEntry.employee_id.in_(id_chunk),
                            ShiftPlanEntry.shift_date >= start_date,
                            ShiftPlanEntry.shift_date <= end_date,
                            ShiftPlanEntry.cancelled_at.is_(None),
                            cast(ShiftPlanEntry.approval_status, String) == EntryApprovalStatus.APPROVED.value,
                            cast(ShiftPlan.status, String).in_(
                                [ShiftPlanStatus.PUBLISHED.value, ShiftPlanStatus.LOCKED.value]
                            ),
                        )
                    )
                    .order_by(
                        ShiftPlanEntry.is_published_active.desc(),
                        ShiftPlan.published_at.desc(),
                        ShiftPlanEntry.split_index.asc(),
                    )
                )
                for entry in (await self.db.execute(roster_stmt)).scalars().all():
                    roster_by_emp_date.setdefault((entry.employee_id, entry.shift_date), entry)

        # 2. Effective-dated assignments (temporary & permanent)
        temp_assign_by_emp: Dict[uuid.UUID, List[EmployeeShiftAssignment]] = {}
        perm_assign_by_emp: Dict[uuid.UUID, List[EmployeeShiftAssignment]] = {}
        if cid:
            for id_chunk in _chunked(emp_ids):
                assign_stmt = (
                    select(EmployeeShiftAssignment)
                    .where(
                        and_(
                            EmployeeShiftAssignment.company_id == cid,
                            EmployeeShiftAssignment.employee_id.in_(id_chunk),
                            EmployeeShiftAssignment.effective_from <= end_date,
                            or_(
                                EmployeeShiftAssignment.effective_to.is_(None),
                                EmployeeShiftAssignment.effective_to >= start_date,
                            ),
                        )
                    )
                    .order_by(EmployeeShiftAssignment.effective_from.desc(), EmployeeShiftAssignment.created_at.desc())
                )
                for a in (await self.db.execute(assign_stmt)).scalars().all():
                    if getattr(a, "is_temporary", False):
                        temp_assign_by_emp.setdefault(a.employee_id, []).append(a)
                    else:
                        perm_assign_by_emp.setdefault(a.employee_id, []).append(a)

        # 3. Shifts (strictly company-scoped) + ShiftVersions + scoped defaults
        shifts_by_id: Dict[uuid.UUID, Shift] = {}
        shifts_by_name: Dict[str, Shift] = {}
        default_org_shift: Shift | None = None
        default_branch_shift: Dict[uuid.UUID, Shift] = {}
        default_dept_id_shift: Dict[uuid.UUID, Shift] = {}
        default_dept_name_shift: Dict[str, Shift] = {}
        versions_by_shift: Dict[uuid.UUID, List[ShiftVersion]] = {}
        versions_by_id: Dict[uuid.UUID, ShiftVersion] = {}

        if cid:
            all_shifts = list(
                (
                    await self.db.execute(
                        select(Shift).where(and_(Shift.company_id == cid, Shift.deleted_at.is_(None)))
                    )
                )
                .scalars()
                .all()
            )
            for s in all_shifts:
                shifts_by_id[s.id] = s
                if s.name:
                    shifts_by_name.setdefault(s.name.strip().lower(), s)
                if s.is_default and s.is_active:
                    dept_id_val = getattr(s, "department_id", None)
                    dept_name_val = (getattr(s, "department", None) or "").strip().lower()
                    br_id_val = getattr(s, "branch_id", None)
                    if dept_id_val:
                        default_dept_id_shift.setdefault(dept_id_val, s)
                    elif dept_name_val:
                        default_dept_name_shift.setdefault(dept_name_val, s)
                    elif br_id_val:
                        default_branch_shift.setdefault(br_id_val, s)
                    else:
                        if default_org_shift is None:
                            default_org_shift = s

            shift_ids = list(shifts_by_id.keys())
            if shift_ids:
                try:
                    async with self.db.begin_nested():
                        ver_rows = (
                            await self.db.execute(
                                select(ShiftVersion)
                                .where(and_(ShiftVersion.company_id == cid, ShiftVersion.shift_id.in_(shift_ids)))
                                .order_by(ShiftVersion.effective_from.desc(), ShiftVersion.version_number.desc())
                            )
                        ).scalars().all()
                    for v in ver_rows:
                        versions_by_shift.setdefault(v.shift_id, []).append(v)
                        versions_by_id[v.id] = v
                except Exception:
                    pass

        # 4. Holidays & Optional Holiday Selections
        all_holidays: List[HolidayCalendar] = []
        approved_opt_ids_by_emp: Dict[uuid.UUID, set[uuid.UUID]] = {}
        if cid:
            hol_stmt = select(HolidayCalendar).where(
                and_(
                    HolidayCalendar.company_id == cid,
                    HolidayCalendar.is_archived == False,  # noqa: E712
                    or_(
                        and_(HolidayCalendar.holiday_date >= start_date, HolidayCalendar.holiday_date <= end_date),
                        and_(
                            HolidayCalendar.is_recurring == True,  # noqa: E712
                            func.extract("year", HolidayCalendar.holiday_date) <= end_date.year,
                        ),
                    ),
                )
            )
            all_holidays = list((await self.db.execute(hol_stmt)).scalars().all())

            try:
                async with self.db.begin_nested():
                    for id_chunk in _chunked(emp_ids):
                        opt_rows = (
                            await self.db.execute(
                                select(
                                    EmployeeOptionalHolidaySelection.employee_id,
                                    EmployeeOptionalHolidaySelection.holiday_id,
                                ).where(
                                    and_(
                                        EmployeeOptionalHolidaySelection.company_id == cid,
                                        EmployeeOptionalHolidaySelection.employee_id.in_(id_chunk),
                                        EmployeeOptionalHolidaySelection.status == "APPROVED",
                                    )
                                )
                            )
                        ).all()
                        for emp_id, hol_id in opt_rows:
                            approved_opt_ids_by_emp.setdefault(emp_id, set()).add(hol_id)
            except Exception:
                pass

        # 5. Approved leaves (supports FULL_DAY vs HALF_DAY/FIRST_HALF/SECOND_HALF)
        leaves_by_emp: Dict[uuid.UUID, Dict[date, str]] = {}
        try:
            from app.models.leave import LeaveRequest

            for id_chunk in _chunked(emp_ids):
                leave_stmt = select(
                    LeaveRequest.employee_id,
                    LeaveRequest.start_date,
                    LeaveRequest.end_date,
                    LeaveRequest.duration_type,
                ).where(
                    and_(
                        LeaveRequest.employee_id.in_(id_chunk),
                        func.upper(LeaveRequest.status) == "APPROVED",
                        LeaveRequest.start_date <= end_date,
                        LeaveRequest.end_date >= start_date,
                    )
                )
                for emp_id, l_start, l_end, dur_type in (await self.db.execute(leave_stmt)).all():
                    dur_norm = (dur_type or "FULL_DAY").strip().upper()
                    bucket = leaves_by_emp.setdefault(emp_id, {})
                    cur = max(l_start, start_date)
                    fin = min(l_end, end_date)
                    while cur <= fin:
                        if cur not in bucket or dur_norm == "FULL_DAY":
                            bucket[cur] = dur_norm
                        cur += timedelta(days=1)
        except Exception as exc:
            logger.debug("Leave query skipped in ShiftService: %s", exc)

        # 6. CompanySettings fallback schedule
        comp_settings: CompanySettings | None = None
        if cid:
            comp_settings = (
                await self.db.execute(select(CompanySettings).where(CompanySettings.company_id == cid))
            ).scalar_one_or_none()

        # 7. Finalized historical attendance snapshots (preserve immutable schedule snapshots)
        finalized_att_by_emp_date: Dict[Tuple[uuid.UUID, date], Attendance] = {}
        if respect_finalized_attendance and cid:
            for id_chunk in _chunked(emp_ids):
                att_rows = (
                    await self.db.execute(
                        select(Attendance).where(
                            and_(
                                Attendance.company_id == cid,
                                Attendance.employee_id.in_(id_chunk),
                                Attendance.date >= start_date,
                                Attendance.date <= end_date,
                                Attendance.scheduled_start.is_not(None),
                                Attendance.scheduled_end.is_not(None),
                                or_(
                                    Attendance.check_out_time.is_not(None),
                                    Attendance.auto_closed == True,  # noqa: E712
                                    Attendance.attendance_state == AttendanceState.CORRECTED.value,
                                ),
                            )
                        )
                    )
                ).scalars().all()
                for att in att_rows:
                    finalized_att_by_emp_date[(att.employee_id, att.date)] = att

        years_in_range = list(range(start_date.year, end_date.year + 1))

        output: Dict[uuid.UUID, List[ResolvedShift]] = {}
        for emp in employees:
            tz = tz_by_emp[emp.id]
            pol = select_policy_for_employee(
                policy_map, cid, branch_id=getattr(emp, "branch_id", None), department_id=getattr(emp, "department_id", None)
            )
            emp_holidays_mandatory: Dict[date, str] = {}
            emp_holidays_optional: Dict[date, str] = {}
            approved_opt_ids = approved_opt_ids_by_emp.get(emp.id, set())

            for h in all_holidays:
                if not _is_holiday_applicable_to_employee(h, emp):
                    continue
                target_dates: List[date] = []
                if start_date <= h.holiday_date <= end_date:
                    target_dates.append(h.holiday_date)
                if h.is_recurring:
                    for yr in years_in_range:
                        if yr >= h.holiday_date.year:
                            proj = project_holiday_date(h.holiday_date, yr)
                            if start_date <= proj <= end_date and proj not in target_dates:
                                target_dates.append(proj)
                for td in target_dates:
                    if not h.is_optional:
                        emp_holidays_mandatory.setdefault(td, h.holiday_name)
                    elif h.id in approved_opt_ids:
                        emp_holidays_optional.setdefault(td, h.holiday_name)

            emp_leaves = leaves_by_emp.get(emp.id, {})
            emp_temp_assigns = temp_assign_by_emp.get(emp.id, [])
            emp_perm_assigns = perm_assign_by_emp.get(emp.id, [])
            emp_ws_list = weekly_off_by_emp.get(emp.id, [])

            legacy_shift_obj: Shift | None = None
            if emp.shift_id and emp.shift_id in shifts_by_id:
                legacy_shift_obj = shifts_by_id[emp.shift_id]
            elif emp.shift and emp.shift.strip().lower() in shifts_by_name:
                legacy_shift_obj = shifts_by_name[emp.shift.strip().lower()]

            dept_def = (
                default_dept_id_shift.get(getattr(emp, "department_id", None))
                or default_dept_name_shift.get((getattr(emp, "department", None) or "").strip().lower())
            )
            loc_def = default_branch_shift.get(getattr(emp, "branch_id", None))

            emp_results: List[ResolvedShift] = []
            for d in self._date_range(start_date, end_date):
                # Tier 1: Finalized Historical Attendance Snapshot
                finalized_att = finalized_att_by_emp_date.get((emp.id, d))
                if finalized_att is not None:
                    start_dt = to_company_local(finalized_att.scheduled_start, tz)
                    end_dt = to_company_local(finalized_att.scheduled_end, tz)
                    gross = round(max(0.0, elapsed_seconds(start_dt, end_dt) / 3600.0), 2)
                    break_mins = int(round((finalized_att.break_duration or 0.0) * 60))
                    net = round(max(0.0, gross - (break_mins / 60.0)), 2)
                    is_hol = bool(finalized_att.is_holiday_work) or (d in emp_holidays_mandatory) or (d in emp_holidays_optional)
                    hol_name = emp_holidays_mandatory.get(d) or emp_holidays_optional.get(d)
                    snap_pct = getattr(finalized_att, "night_premium_percent", None)
                    ver_id = getattr(finalized_att, "shift_version_id", None)
                    ver_obj = versions_by_id.get(ver_id) if ver_id else None
                    emp_results.append(
                        ResolvedShift(
                            shift_id=finalized_att.shift_id,
                            shift_name=finalized_att.shift_name or "Recorded Shift",
                            source="historical_attendance",
                            business_date=d,
                            start_dt=start_dt,
                            end_dt=end_dt,
                            is_overnight=end_dt.date() > start_dt.date(),
                            grace_period_mins=ver_obj.grace_period_minutes if ver_obj else DEFAULT_GRACE_PERIOD_MINS,
                            break_duration_mins=break_mins,
                            scheduled_gross_hours=gross,
                            scheduled_net_hours=net,
                            is_off=bool(finalized_att.is_off_day_work),
                            off_reason=None,
                            is_holiday=is_hol,
                            holiday_name=hol_name,
                            night_shift=end_dt.date() > start_dt.date(),
                            night_premium_percent=Decimal(str(snap_pct)) if snap_pct is not None else Decimal("0.00"),
                            working_days=list(DEFAULT_WORKING_DAYS),
                            is_holiday_work_override=bool(finalized_att.is_holiday_work),
                            shift_version=ver_obj.version_number if ver_obj else None,
                            shift_version_id=ver_id,
                            work_location=emp.work_location,
                        )
                    )
                    continue

                roster_entry = roster_by_emp_date.get((emp.id, d))

                # Resolve baseline non-roster shift according to configured precedence
                temp_assign = next(
                    (a for a in emp_temp_assigns if a.effective_from <= d and (a.effective_to is None or a.effective_to >= d)),
                    None,
                )
                perm_assign = next(
                    (a for a in emp_perm_assigns if a.effective_from <= d and (a.effective_to is None or a.effective_to >= d)),
                    None,
                )

                base_cfg, base_source = self._select_precedence_baseline(
                    pol.shift_resolution_precedence,
                    temp_assign=temp_assign,
                    perm_assign=perm_assign,
                    legacy_shift=legacy_shift_obj,
                    dept_default=dept_def,
                    loc_default=loc_def,
                    org_default=default_org_shift,
                    shifts_by_id=shifts_by_id,
                    versions_by_shift=versions_by_shift,
                    versions_by_id=versions_by_id,
                    business_date=d,
                )

                # Weekly off check on date d for non-override non-holiday days
                is_wo = self._resolve_weekly_off_for_date(d, emp_ws_list, pol, base_cfg, comp_settings)

                # Tier 2 & 3: Mandatory Holiday vs Approved Holiday-Working Override
                if d in emp_holidays_mandatory:
                    hol_name = emp_holidays_mandatory[d]
                    if roster_entry is not None and roster_entry.is_override and roster_entry.shift_type not in _ROSTER_OFF_TYPES:
                        emp_results.append(
                            self._resolve_roster_entry(
                                roster_entry,
                                emp,
                                d,
                                tz,
                                shifts_by_id,
                                versions_by_shift,
                                versions_by_id,
                                base_cfg,
                                is_holiday=True,
                                holiday_name=hol_name,
                                is_off_override=False,
                                off_reason_override=None,
                                is_holiday_work_override=True,
                                comp_settings=comp_settings,
                                policy=pol,
                            )
                        )
                    else:
                        emp_results.append(
                            self._build_from_config_or_unassigned(
                                base_cfg,
                                base_source,
                                emp,
                                d,
                                tz,
                                is_off=True,
                                off_reason="holiday",
                                is_holiday=True,
                                holiday_name=hol_name,
                                comp_settings=comp_settings,
                                policy=pol,
                            )
                        )
                    continue

                # Tier 4: Approved Leave (full-day vs partial-day)
                leave_dur = emp_leaves.get(d)
                if leave_dur == "FULL_DAY":
                    emp_results.append(
                        self._build_from_config_or_unassigned(
                            base_cfg,
                            base_source,
                            emp,
                            d,
                            tz,
                            is_off=True,
                            off_reason="leave",
                            is_holiday=False,
                            holiday_name=None,
                            comp_settings=comp_settings,
                            policy=pol,
                            leave_duration_type=leave_dur,
                        )
                    )
                    continue

                # Tier 4b: Approved Optional Holiday
                if d in emp_holidays_optional and not (
                    roster_entry is not None and roster_entry.is_override and roster_entry.shift_type not in _ROSTER_OFF_TYPES
                ):
                    hol_name = emp_holidays_optional[d]
                    emp_results.append(
                        self._build_from_config_or_unassigned(
                            base_cfg,
                            base_source,
                            emp,
                            d,
                            tz,
                            is_off=True,
                            off_reason="holiday",
                            is_holiday=True,
                            holiday_name=hol_name,
                            is_optional_holiday=True,
                            comp_settings=comp_settings,
                            policy=pol,
                            leave_duration_type=leave_dur,
                        )
                    )
                    continue

                # Tier 5: Configurable Precedence Evaluation (Published Roster vs Temp/Employee/Defaults)
                chosen: ResolvedShift | None = None
                for tier in pol.shift_resolution_precedence:
                    if tier == "PUBLISHED_ROSTER" and roster_entry is not None:
                        chosen = self._resolve_roster_entry(
                            roster_entry,
                            emp,
                            d,
                            tz,
                            shifts_by_id,
                            versions_by_shift,
                            versions_by_id,
                            base_cfg,
                            is_holiday=(roster_entry.shift_type == ShiftType.HOLIDAY),
                            holiday_name=None,
                            is_off_override=None,
                            off_reason_override=None,
                            is_holiday_work_override=bool(roster_entry.is_override),
                            comp_settings=comp_settings,
                            policy=pol,
                            leave_duration_type=leave_dur,
                        )
                        break
                    elif tier == "TEMPORARY_ASSIGNMENT" and temp_assign is not None and temp_assign.shift_id in shifts_by_id:
                        t_cfg = self._select_effective_config(
                            shifts_by_id[temp_assign.shift_id],
                            versions_by_shift,
                            d,
                            pinned_version_id=getattr(temp_assign, "shift_version_id", None),
                            versions_by_id=versions_by_id,
                        )
                        t_wo = self._resolve_weekly_off_for_date(d, emp_ws_list, pol, t_cfg, comp_settings)
                        chosen = self._build_from_config_or_unassigned(
                            t_cfg,
                            "temporary_assignment",
                            emp,
                            d,
                            tz,
                            is_off=t_wo,
                            off_reason="weekly_off" if t_wo else None,
                            is_holiday=False,
                            holiday_name=None,
                            comp_settings=comp_settings,
                            policy=pol,
                            leave_duration_type=leave_dur,
                        )
                        break
                    elif tier == "EMPLOYEE_SHIFT" and (perm_assign is not None or legacy_shift_obj is not None):
                        if base_cfg is not None and base_source in ("assignment", "company_shifts"):
                            chosen = self._build_from_config_or_unassigned(
                                base_cfg,
                                base_source,
                                emp,
                                d,
                                tz,
                                is_off=is_wo,
                                off_reason="weekly_off" if is_wo else None,
                                is_holiday=False,
                                holiday_name=None,
                                comp_settings=comp_settings,
                                policy=pol,
                                leave_duration_type=leave_dur,
                            )
                            break
                    elif tier == "DEPARTMENT_DEFAULT" and dept_def is not None:
                        d_cfg = self._select_effective_config(dept_def, versions_by_shift, d)
                        d_wo = self._resolve_weekly_off_for_date(d, emp_ws_list, pol, d_cfg, comp_settings)
                        chosen = self._build_from_config_or_unassigned(
                            d_cfg,
                            "department_default",
                            emp,
                            d,
                            tz,
                            is_off=d_wo,
                            off_reason="weekly_off" if d_wo else None,
                            is_holiday=False,
                            holiday_name=None,
                            comp_settings=comp_settings,
                            policy=pol,
                            leave_duration_type=leave_dur,
                        )
                        break
                    elif tier == "LOCATION_DEFAULT" and loc_def is not None:
                        l_cfg = self._select_effective_config(loc_def, versions_by_shift, d)
                        l_wo = self._resolve_weekly_off_for_date(d, emp_ws_list, pol, l_cfg, comp_settings)
                        chosen = self._build_from_config_or_unassigned(
                            l_cfg,
                            "location_default",
                            emp,
                            d,
                            tz,
                            is_off=l_wo,
                            off_reason="weekly_off" if l_wo else None,
                            is_holiday=False,
                            holiday_name=None,
                            comp_settings=comp_settings,
                            policy=pol,
                            leave_duration_type=leave_dur,
                        )
                        break
                    elif tier == "ORGANIZATION_DEFAULT" and default_org_shift is not None:
                        o_cfg = self._select_effective_config(default_org_shift, versions_by_shift, d)
                        o_wo = self._resolve_weekly_off_for_date(d, emp_ws_list, pol, o_cfg, comp_settings)
                        chosen = self._build_from_config_or_unassigned(
                            o_cfg,
                            "company_default",
                            emp,
                            d,
                            tz,
                            is_off=o_wo,
                            off_reason="weekly_off" if o_wo else None,
                            is_holiday=False,
                            holiday_name=None,
                            comp_settings=comp_settings,
                            policy=pol,
                            leave_duration_type=leave_dur,
                        )
                        break

                if chosen is None:
                    chosen = self._build_from_config_or_unassigned(
                        base_cfg,
                        base_source,
                        emp,
                        d,
                        tz,
                        is_off=is_wo,
                        off_reason="weekly_off" if is_wo else None,
                        is_holiday=False,
                        holiday_name=None,
                        comp_settings=comp_settings,
                        policy=pol,
                        leave_duration_type=leave_dur,
                    )

                emp_results.append(chosen)

            output[emp.id] = emp_results

        return output

    async def resolve_for_timestamp(
        self,
        employee: Employee,
        check_time_utc: datetime,
        tz: ZoneInfo | None = None,
    ) -> Tuple[ResolvedShift, date]:
        """Resolve shift for a specific timestamp, keeping overnight shifts mapped to start business_date."""
        if tz is None:
            tz = await get_employee_tz(self.db, employee)

        check_local = to_company_local(check_time_utc, tz)
        center_date = check_local.date()

        candidates = await self.resolve_range(
            employee,
            center_date - timedelta(days=1),
            center_date + timedelta(days=1),
            tz,
            respect_finalized_attendance=False,
        )

        # Pass 1: Working assigned shift whose core [start_dt, end_dt] actively contains check_time_utc
        for resolved in candidates:
            if not resolved.is_off and not resolved.is_unassigned and is_time_in_window(
                check_time_utc, resolved.start_dt, resolved.end_dt
            ):
                return resolved, resolved.business_date

        # Pass 2: Any shift whose core [start_dt, end_dt] contains check_time_utc
        for resolved in candidates:
            if not resolved.is_unassigned and is_time_in_window(check_time_utc, resolved.start_dt, resolved.end_dt):
                return resolved, resolved.business_date

        # Pass 3: Check-in/out window [start - 120m, end + 240m], working shifts first, closest start_dt
        in_window = [
            resolved
            for resolved in candidates
            if not resolved.is_unassigned
            and is_time_in_window(
                check_time_utc,
                checkin_window_start(resolved.start_dt, 120),
                checkout_window_end(resolved.end_dt, 240),
            )
        ]
        if in_window:
            in_window.sort(key=lambda r: (r.is_off, abs(elapsed_seconds(r.start_dt, check_time_utc))))
            best = in_window[0]
            return best, best.business_date

        # Pass 4: Local calendar date
        for resolved in candidates:
            if resolved.business_date == center_date:
                return resolved, center_date

        fallback = await self.resolve_for_date(employee, center_date, tz, respect_finalized_attendance=False)
        return fallback, center_date

    def evaluate_checkin(self, resolved: ResolvedShift, check_in_utc: datetime) -> CheckinEval:
        """Evaluate check-in against resolved shift rules in UTC (DST-safe)."""
        if resolved.is_unassigned:
            return CheckinEval(
                is_late=False,
                late_minutes=0,
                is_off_day_work=False,
                is_holiday_work=resolved.is_holiday,
            )
        if resolved.is_off:
            return CheckinEval(
                is_late=False,
                late_minutes=0,
                is_off_day_work=not resolved.is_holiday,
                is_holiday_work=resolved.is_holiday,
            )

        grace_threshold = to_utc(resolved.start_dt) + timedelta(minutes=resolved.grace_period_mins)
        check_utc = to_utc(check_in_utc)

        if check_utc > grace_threshold:
            late_minutes = max(0, int(elapsed_seconds(resolved.start_dt, check_utc) / 60))
            return CheckinEval(
                is_late=True,
                late_minutes=late_minutes,
                is_off_day_work=False,
                is_holiday_work=resolved.is_holiday,
            )

        return CheckinEval(
            is_late=False,
            late_minutes=0,
            is_off_day_work=False,
            is_holiday_work=resolved.is_holiday,
        )

    def evaluate_checkout(
        self,
        resolved: ResolvedShift,
        check_in_utc: datetime,
        check_out_utc: datetime,
        logged_break_hours: float,
        *,
        policy: EffectiveRosterPolicy | None = None,
    ) -> CheckoutEval:
        """Evaluate check-out using effective shift net/gross duration, break policy, and DST-safe UTC elapsed time."""
        gross_hours = max(0.0, elapsed_seconds(check_in_utc, check_out_utc) / 3600.0)

        from app.core.config import settings

        if logged_break_hours > 0:
            effective_break = logged_break_hours
        elif not resolved.is_off and not resolved.is_unassigned and gross_hours >= settings.ATTENDANCE_AUTO_BREAK_MIN_GROSS_HOURS:
            effective_break = resolved.break_duration_mins / 60.0
        else:
            effective_break = 0.0

        working_hours = max(0.0, gross_hours - effective_break)

        if resolved.is_off:
            ot_off = 0.0
            if policy is not None:
                if resolved.is_holiday and policy.holiday_work_policy == "OVERTIME":
                    ot_off = round(working_hours, 2)
                elif resolved.off_reason == "weekly_off" and policy.weekend_ot_multiplier is not None:
                    ot_off = round(working_hours, 2)
            return CheckoutEval(
                working_hours=round(working_hours, 2),
                is_early_checkout=False,
                early_minutes=0,
                overtime_hours=ot_off,
                computed_overtime_hours=ot_off,
            )

        if resolved.is_unassigned or resolved.scheduled_net_hours <= 0:
            return CheckoutEval(
                working_hours=round(working_hours, 2),
                is_early_checkout=False,
                early_minutes=0,
                overtime_hours=0.0,
                computed_overtime_hours=0.0,
            )

        ot_base = (
            resolved.scheduled_gross_hours
            if (policy is not None and policy.ot_calculation_mode == "GROSS_HOURS")
            else resolved.scheduled_net_hours
        )
        overtime_hours = max(0.0, round(working_hours - ot_base, 2))

        expected_end_utc = to_utc(resolved.end_dt)
        out_utc = to_utc(check_out_utc)
        is_early = out_utc < expected_end_utc
        early_minutes = max(0, int(elapsed_seconds(out_utc, expected_end_utc) / 60)) if is_early else 0

        return CheckoutEval(
            working_hours=round(working_hours, 2),
            is_early_checkout=is_early,
            early_minutes=early_minutes,
            overtime_hours=round(overtime_hours, 2),
            computed_overtime_hours=round(overtime_hours, 2),
        )

    # --- Internal Helpers ---

    def _select_precedence_baseline(
        self,
        precedence: Tuple[str, ...],
        *,
        temp_assign: Optional[EmployeeShiftAssignment],
        perm_assign: Optional[EmployeeShiftAssignment],
        legacy_shift: Optional[Shift],
        dept_default: Optional[Shift],
        loc_default: Optional[Shift],
        org_default: Optional[Shift],
        shifts_by_id: Dict[uuid.UUID, Shift],
        versions_by_shift: Dict[uuid.UUID, List[ShiftVersion]],
        versions_by_id: Dict[uuid.UUID, ShiftVersion],
        business_date: date,
    ) -> Tuple[Optional[_EffectiveShiftConfig], ShiftSource]:
        for tier in precedence:
            if tier == "TEMPORARY_ASSIGNMENT" and temp_assign and temp_assign.shift_id in shifts_by_id:
                return (
                    self._select_effective_config(
                        shifts_by_id[temp_assign.shift_id],
                        versions_by_shift,
                        business_date,
                        pinned_version_id=getattr(temp_assign, "shift_version_id", None),
                        versions_by_id=versions_by_id,
                    ),
                    "temporary_assignment",
                )
            elif tier == "EMPLOYEE_SHIFT":
                if perm_assign and perm_assign.shift_id in shifts_by_id:
                    return (
                        self._select_effective_config(
                            shifts_by_id[perm_assign.shift_id],
                            versions_by_shift,
                            business_date,
                            pinned_version_id=getattr(perm_assign, "shift_version_id", None),
                            versions_by_id=versions_by_id,
                        ),
                        "assignment",
                    )
                if legacy_shift is not None:
                    return self._select_effective_config(legacy_shift, versions_by_shift, business_date), "company_shifts"
            elif tier == "DEPARTMENT_DEFAULT" and dept_default is not None:
                return self._select_effective_config(dept_default, versions_by_shift, business_date), "department_default"
            elif tier == "LOCATION_DEFAULT" and loc_default is not None:
                return self._select_effective_config(loc_default, versions_by_shift, business_date), "location_default"
            elif tier == "ORGANIZATION_DEFAULT" and org_default is not None:
                return self._select_effective_config(org_default, versions_by_shift, business_date), "company_default"

        return None, "unassigned"

    def _resolve_weekly_off_for_date(
        self,
        d: date,
        emp_ws_list: List[EmployeeWeeklyOffSchedule],
        policy: EffectiveRosterPolicy,
        base_cfg: _EffectiveShiftConfig | None,
        comp_settings: CompanySettings | None,
    ) -> bool:
        for ws in emp_ws_list:
            if ws.effective_from <= d and (ws.effective_to is None or ws.effective_to >= d):
                return evaluate_weekly_off_schedule(ws, d)
        if policy.policy_id is not None and policy.default_weekly_off_days is not None:
            return d.weekday() in policy.default_weekly_off_days
        if base_cfg is not None and base_cfg.working_days:
            return d.strftime("%a") not in base_cfg.working_days
        if comp_settings and getattr(comp_settings, "working_days", None):
            norm = _normalize_working_days(comp_settings.working_days)
            if norm:
                return d.strftime("%a") not in norm
        return False

    def _select_effective_config(
        self,
        shift: Shift,
        versions_by_shift: Dict[uuid.UUID, List[ShiftVersion]],
        business_date: date,
        *,
        pinned_version_id: Optional[uuid.UUID] = None,
        versions_by_id: Optional[Dict[uuid.UUID, ShiftVersion]] = None,
    ) -> _EffectiveShiftConfig:
        chosen: ShiftVersion | None = None
        if pinned_version_id and versions_by_id and pinned_version_id in versions_by_id:
            chosen = versions_by_id[pinned_version_id]
        else:
            ver_list = versions_by_shift.get(shift.id) or []
            for v in ver_list:
                if v.effective_from <= business_date and (v.effective_to is None or v.effective_to >= business_date):
                    chosen = v
                    break

        if chosen is not None:
            return _EffectiveShiftConfig(
                shift_id=shift.id,
                shift_version_id=chosen.id,
                code=chosen.code,
                name=chosen.name,
                start_time=chosen.start_time,
                end_time=chosen.end_time,
                is_overnight=bool(chosen.is_overnight or (chosen.end_time < chosen.start_time)),
                grace_period_minutes=int(chosen.grace_period_minutes),
                break_duration_minutes=int(chosen.break_duration_minutes),
                is_night_shift=bool(chosen.is_night_shift),
                night_premium_percent=Decimal(str(chosen.night_premium_percent or "0.00")),
                night_premium_fixed_paise=int(getattr(chosen, "night_premium_fixed_paise", 0) or 0),
                working_days=_normalize_working_days(chosen.working_days, fallback=list(DEFAULT_WORKING_DAYS)),
                version_number=chosen.version_number,
            )

        return _EffectiveShiftConfig(
            shift_id=shift.id,
            shift_version_id=None,
            code=shift.code,
            name=shift.name,
            start_time=shift.start_time,
            end_time=shift.end_time,
            is_overnight=bool(shift.is_overnight or (shift.end_time < shift.start_time)),
            grace_period_minutes=int(shift.grace_period_minutes),
            break_duration_minutes=int(shift.break_duration_minutes),
            is_night_shift=bool(shift.is_night_shift),
            night_premium_percent=Decimal(str(shift.night_premium_percent or "0.00")),
            night_premium_fixed_paise=int(getattr(shift, "night_premium_fixed_paise", 0) or 0),
            working_days=_normalize_working_days(shift.working_days, fallback=list(DEFAULT_WORKING_DAYS)),
            version_number=getattr(shift, "version", None),
        )

    def _effective_working_days_list(
        self,
        comp_settings: CompanySettings | None,
        policy: EffectiveRosterPolicy | None,
    ) -> List[str]:
        if policy is not None and policy.policy_id is not None and policy.default_weekly_off_days is not None:
            offs = set(policy.default_weekly_off_days)
            return [_WEEKDAY_ABBR[i] for i in range(7) if i not in offs]
        if comp_settings and getattr(comp_settings, "working_days", None):
            norm = _normalize_working_days(comp_settings.working_days)
            if norm:
                return norm
        return []

    def _resolve_roster_entry(
        self,
        entry: ShiftPlanEntry,
        employee: Employee,
        business_date: date,
        tz: ZoneInfo,
        shifts_by_id: Dict[uuid.UUID, Shift],
        versions_by_shift: Dict[uuid.UUID, List[ShiftVersion]],
        versions_by_id: Dict[uuid.UUID, ShiftVersion],
        base_cfg: _EffectiveShiftConfig | None,
        *,
        is_holiday: bool,
        holiday_name: str | None,
        is_off_override: bool | None,
        off_reason_override: OffReason | None,
        is_holiday_work_override: bool,
        comp_settings: CompanySettings | None,
        policy: EffectiveRosterPolicy | None = None,
        leave_duration_type: str | None = None,
    ) -> ResolvedShift:
        is_off_type = entry.shift_type in _ROSTER_OFF_TYPES
        if is_off_override is not None:
            is_off = is_off_override
            off_reason = off_reason_override
        elif is_off_type:
            is_off = True
            if entry.shift_type == ShiftType.HOLIDAY:
                off_reason = "holiday"
            elif entry.shift_type == ShiftType.LEAVE:
                off_reason = "leave"
            elif entry.shift_type == ShiftType.WEEKLY_OFF:
                off_reason = "weekly_off"
            else:
                off_reason = "roster_off"
        else:
            is_off = False
            off_reason = None

        linked_shift = shifts_by_id.get(entry.shift_id) if entry.shift_id else None
        pinned_ver_id = getattr(entry, "shift_version_id", None)
        shift_cfg = (
            self._select_effective_config(
                linked_shift,
                versions_by_shift,
                business_date,
                pinned_version_id=pinned_ver_id,
                versions_by_id=versions_by_id,
            )
            if linked_shift
            else base_cfg
        )

        # Honor entry snapshot fields first (preserves immutable published snapshot R08/R21!)
        start_t = entry.start_time or (shift_cfg.start_time if shift_cfg else None)
        end_t = entry.end_time or (shift_cfg.end_time if shift_cfg else None)

        if start_t is None or end_t is None:
            midnight = combine_local(business_date, time(0, 0), tz)
            return ResolvedShift(
                shift_id=linked_shift.id if linked_shift else None,
                shift_name=getattr(entry, "shift_name", None) or f"Roster: {entry.shift_type.value}",
                source="roster",
                business_date=business_date,
                start_dt=midnight,
                end_dt=midnight,
                is_overnight=False,
                grace_period_mins=0,
                break_duration_mins=0,
                scheduled_gross_hours=0.0,
                scheduled_net_hours=0.0,
                is_off=is_off or is_off_type,
                off_reason=off_reason,
                is_holiday=is_holiday or (entry.shift_type == ShiftType.HOLIDAY),
                holiday_name=holiday_name,
                night_shift=False,
                night_premium_percent=Decimal("0.00"),
                working_days=shift_cfg.working_days if shift_cfg else self._effective_working_days_list(comp_settings, policy),
                is_holiday_work_override=is_holiday_work_override,
                shift_version=shift_cfg.version_number if shift_cfg else None,
                shift_version_id=pinned_ver_id or (shift_cfg.shift_version_id if shift_cfg else None),
                shift_code=getattr(entry, "shift_code", None) or (shift_cfg.code if shift_cfg else None),
                work_location=entry.work_location or employee.work_location,
                leave_duration_type=leave_duration_type,
            )

        is_overnight = bool(getattr(entry, "is_overnight", None) if getattr(entry, "is_overnight", None) is not None else (end_t <= start_t))
        break_mins = (
            int(entry.break_duration_minutes)
            if entry.break_duration_minutes is not None
            else (shift_cfg.break_duration_minutes if shift_cfg else DEFAULT_BREAK_MINUTES)
        )
        grace_mins = shift_cfg.grace_period_minutes if shift_cfg else DEFAULT_GRACE_PERIOD_MINS
        night_shift = bool((shift_cfg.is_night_shift if shift_cfg else False) or entry.shift_type == ShiftType.NIGHT or is_overnight)
        entry_np = getattr(entry, "night_premium_percent", None)
        night_premium = (
            Decimal(str(entry_np))
            if entry_np is not None
            else (shift_cfg.night_premium_percent if shift_cfg else Decimal("0.00"))
        )
        night_fixed = shift_cfg.night_premium_fixed_paise if shift_cfg else 0
        working_days = shift_cfg.working_days if shift_cfg else self._effective_working_days_list(comp_settings, policy)

        start_dt = shift_start_datetime(business_date, start_t, tz)
        end_dt = shift_end_datetime(business_date, start_t, end_t, is_overnight, tz)
        gross_hours = round(max(0.0, elapsed_seconds(start_dt, end_dt) / 3600.0), 2)
        net_hours = round(max(0.0, gross_hours - (break_mins / 60.0)), 2)

        shift_name = (
            getattr(entry, "shift_name", None)
            or (shift_cfg.name if shift_cfg is not None else f"Roster: {entry.shift_type.value}")
        )

        return ResolvedShift(
            shift_id=linked_shift.id if linked_shift else (shift_cfg.shift_id if shift_cfg else None),
            shift_name=shift_name,
            source="roster",
            business_date=business_date,
            start_dt=start_dt,
            end_dt=end_dt,
            is_overnight=is_overnight,
            grace_period_mins=grace_mins,
            break_duration_mins=break_mins,
            scheduled_gross_hours=gross_hours,
            scheduled_net_hours=net_hours,
            is_off=is_off,
            off_reason=off_reason,
            is_holiday=is_holiday or (entry.shift_type == ShiftType.HOLIDAY),
            holiday_name=holiday_name,
            night_shift=night_shift,
            night_premium_percent=night_premium,
            night_premium_fixed_paise=night_fixed,
            working_days=working_days,
            is_holiday_work_override=is_holiday_work_override,
            shift_version=shift_cfg.version_number if shift_cfg else None,
            shift_version_id=pinned_ver_id or (shift_cfg.shift_version_id if shift_cfg else None),
            shift_code=getattr(entry, "shift_code", None) or (shift_cfg.code if shift_cfg else None),
            work_location=entry.work_location or employee.work_location,
            leave_duration_type=leave_duration_type,
        )

    def _build_from_config_or_unassigned(
        self,
        cfg: _EffectiveShiftConfig | None,
        source: ShiftSource,
        employee: Employee,
        business_date: date,
        tz: ZoneInfo,
        *,
        is_off: bool,
        off_reason: OffReason | None,
        is_holiday: bool,
        holiday_name: str | None,
        is_optional_holiday: bool = False,
        comp_settings: CompanySettings | None = None,
        policy: EffectiveRosterPolicy | None = None,
        leave_duration_type: str | None = None,
    ) -> ResolvedShift:
        if cfg is not None:
            start_dt = shift_start_datetime(business_date, cfg.start_time, tz)
            end_dt = shift_end_datetime(business_date, cfg.start_time, cfg.end_time, cfg.is_overnight, tz)
            gross_hours = round(max(0.0, elapsed_seconds(start_dt, end_dt) / 3600.0), 2)
            net_hours = round(max(0.0, gross_hours - (cfg.break_duration_minutes / 60.0)), 2)
            return ResolvedShift(
                shift_id=cfg.shift_id,
                shift_name=cfg.name,
                source=source,
                business_date=business_date,
                start_dt=start_dt,
                end_dt=end_dt,
                is_overnight=cfg.is_overnight,
                grace_period_mins=cfg.grace_period_minutes,
                break_duration_minutes=cfg.break_duration_minutes,
                scheduled_gross_hours=gross_hours,
                scheduled_net_hours=net_hours,
                is_off=is_off,
                off_reason=off_reason,
                is_holiday=is_holiday,
                holiday_name=holiday_name,
                night_shift=cfg.is_night_shift,
                night_premium_percent=cfg.night_premium_percent,
                night_premium_fixed_paise=cfg.night_premium_fixed_paise,
                working_days=cfg.working_days,
                is_optional_holiday=is_optional_holiday,
                shift_version=cfg.version_number,
                shift_version_id=cfg.shift_version_id,
                shift_code=cfg.code,
                work_location=employee.work_location,
                leave_duration_type=leave_duration_type,
            )

        # Check explicit CompanySettings office schedule ONLY if configured explicitly by tenant
        if comp_settings and comp_settings.office_start_time and comp_settings.office_end_time:
            try:
                start_t = parse_time_str(comp_settings.office_start_time)
                end_t = parse_time_str(comp_settings.office_end_time)
                is_overnight = end_t < start_t
                start_dt = shift_start_datetime(business_date, start_t, tz)
                end_dt = shift_end_datetime(business_date, start_t, end_t, is_overnight, tz)
                gross_hours = round(max(0.0, elapsed_seconds(start_dt, end_dt) / 3600.0), 2)
                net_hours = round(max(0.0, gross_hours - (DEFAULT_BREAK_MINUTES / 60.0)), 2)
                return ResolvedShift(
                    shift_id=None,
                    shift_name="Company Office Schedule",
                    source="company_settings",
                    business_date=business_date,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    is_overnight=is_overnight,
                    grace_period_mins=DEFAULT_GRACE_PERIOD_MINS,
                    break_duration_minutes=DEFAULT_BREAK_MINUTES,
                    scheduled_gross_hours=gross_hours,
                    scheduled_net_hours=net_hours,
                    is_off=is_off,
                    off_reason=off_reason,
                    is_holiday=is_holiday,
                    holiday_name=holiday_name,
                    night_shift=is_overnight,
                    night_premium_percent=Decimal("0.00"),
                    night_premium_fixed_paise=0,
                    working_days=self._effective_working_days_list(comp_settings, policy),
                    is_optional_holiday=is_optional_holiday,
                    work_location=employee.work_location,
                    leave_duration_type=leave_duration_type,
                )
            except InvalidTimeFormatError:
                pass

        # R10 & R05: Never silently invent a fake shift if none is configured
        midnight = combine_local(business_date, time(0, 0), tz)
        return ResolvedShift(
            shift_id=None,
            shift_name="Unassigned",
            source="unassigned",
            business_date=business_date,
            start_dt=midnight,
            end_dt=midnight,
            is_overnight=False,
            grace_period_mins=0,
            break_duration_mins=0,
            scheduled_gross_hours=0.0,
            scheduled_net_hours=0.0,
            is_off=is_off,
            off_reason=off_reason,
            is_holiday=is_holiday,
            holiday_name=holiday_name,
            night_shift=False,
            night_premium_percent=Decimal("0.00"),
            night_premium_fixed_paise=0,
            working_days=self._effective_working_days_list(comp_settings, policy),
            is_optional_holiday=is_optional_holiday,
            work_location=employee.work_location,
            is_unassigned=True,
            leave_duration_type=leave_duration_type,
        )

    def _date_range(self, start: date, end: date):
        current = start
        while current <= end:
            yield current
            current += timedelta(days=1)

    async def _get_default_shift(self, company_id: uuid.UUID) -> Shift | None:
        stmt = select(Shift).where(
            and_(
                Shift.company_id == company_id,
                Shift.is_default.is_(True),
                Shift.is_active.is_(True),
                Shift.deleted_at.is_(None),
            )
        )
        return (await self.db.execute(stmt)).scalars().first()
