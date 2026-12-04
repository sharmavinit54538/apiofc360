"""Authoritative Cross-Module Attendance Schedule & Calculation Engine.

Single source of truth shared by:
- Face & Manual Attendance check-in / check-out / breaks
- Employee & Team schedules (/shifts/me/schedule, /face/me, /attendance/*)
- Attendance Analytics & AI Attendance Monitor
- Payroll calculations & holiday-working overrides

Explicit Conflict-Resolution Precedence (documented and identical across single-date and range calls):
1. Finalized Historical Attendance snapshot (preserved verbatim so future shift/roster edits
   never alter finalized attendance/payroll).
2. Mandatory Applicable Holiday (`HolidayCalendar`, non-archived, `is_optional=False`,
   strictly matching company + employee branch/department/state; branchless employees see ONLY
   company-wide holidays). Includes projected recurring holidays (incl. Feb 29 -> Feb 28).
3. Approved Holiday-Working Override (`PUBLISHED` + `APPROVED` `ShiftPlanEntry` with
   `is_override=True` and a working `shift_type`). Marks `is_holiday=True, is_off=False,
   is_holiday_work_override=True`.
4. Approved Leave (`LeaveRequest` with `status='APPROVED'`).
5. Published & Approved Roster Entry (`ShiftPlan.status='PUBLISHED'` & `ShiftPlanEntry.approval_status='APPROVED'`),
   validating `Shift.company_id == company_id` and honoring roster-level time/break overrides
   over template timings.
6. Approved Employee Optional Holiday Selection (`EmployeeOptionalHolidaySelection` `status='APPROVED'`).
   Unselected or unapproved optional holidays NEVER mark an employee off.
7. Effective-Dated Employee Shift Assignment (`EmployeeShiftAssignment`) using the historical
   `ShiftVersion` active on `business_date` and checking weekly off via `working_days`.
8. Legacy `Employee.shift_id` / `Employee.shift` (`source='company_shifts'`), using historical
   `ShiftVersion` and checking weekly off via `working_days`.
9. Active Company Default Shift (`Shift.is_default=True`, `is_active=True`, `deleted_at IS NULL`),
   using historical `ShiftVersion` and checking weekly off via `working_days`.
10. CompanySettings work schedule / fallback (`09:00-18:00`, `Mon-Fri`).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Literal, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.models.attendance import Attendance, AttendanceState
from app.attendance.utils.time_parse import InvalidTimeFormatError, parse_time_str
from app.attendance.utils.timezone import (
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
from app.models.employee import Employee
from app.models.onboarding import CompanySettings
from app.models.shift import EmployeeShiftAssignment, Shift, ShiftVersion
from app.models.shift_plan import EntryApprovalStatus, ShiftPlan, ShiftPlanEntry, ShiftPlanStatus, ShiftType
from app.services.calendar_service import _is_holiday_applicable_to_employee, project_holiday_date

logger = logging.getLogger(__name__)

DEFAULT_GRACE_PERIOD_MINS = 15
DEFAULT_BREAK_MINUTES = 60
FALLBACK_SHIFT_START = time(9, 0)
FALLBACK_SHIFT_END = time(18, 0)
DEFAULT_WORKING_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri"]

ShiftSource = Literal[
    "roster",
    "assignment",
    "company_shifts",
    "company_default",
    "fallback",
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


def _normalize_working_days(raw: Any) -> List[str]:
    if not raw or not isinstance(raw, (list, tuple)):
        return list(DEFAULT_WORKING_DAYS)
    normalized: List[str] = []
    for item in raw:
        key = str(item or "").strip().lower()
        if key in _DAY_NORMALIZE:
            val = _DAY_NORMALIZE[key]
            if val not in normalized:
                normalized.append(val)
    return normalized or list(DEFAULT_WORKING_DAYS)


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
    night_premium_percent: float
    working_days: List[str]
    is_holiday_work_override: bool = False
    is_optional_holiday: bool = False
    shift_version: int | None = None
    work_location: str | None = None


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


@dataclass(frozen=True)
class _EffectiveShiftConfig:
    shift_id: uuid.UUID
    name: str
    start_time: time
    end_time: time
    is_overnight: bool
    grace_period_minutes: int
    break_duration_minutes: int
    is_night_shift: bool
    night_premium_percent: float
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
        """Resolve authoritative shift on a single date (delegates to shared range engine for strict parity)."""
        resolved_list = await self.resolve_range(
            employee,
            business_date,
            business_date,
            tz,
            respect_finalized_attendance=respect_finalized_attendance,
        )
        return resolved_list[0]

    async def resolve_range(
        self,
        employee: Employee,
        start_date: date,
        end_date: date,
        tz: ZoneInfo | None = None,
        *,
        respect_finalized_attendance: bool = True,
    ) -> List[ResolvedShift]:
        """Resolve authoritative shifts across `[start_date, end_date]` without N+1 queries."""
        if end_date < start_date:
            start_date, end_date = end_date, start_date

        company_id = employee.company_id
        if tz is None:
            tz = await get_employee_tz(self.db, employee)

        by_emp = await self.resolve_for_employees_range(
            company_id=company_id,
            employees=[employee],
            start_date=start_date,
            end_date=end_date,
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
        if not employees:
            return {}
        by_emp = await self.resolve_for_employees_range(
            company_id=company_id,
            employees=employees,
            start_date=business_date,
            end_date=business_date,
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
        """Bulk authoritative shift resolver across multiple employees and dates (O(1) queries)."""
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
            for e in employees:
                tz_by_emp[e.id] = await get_employee_tz(self.db, e, fallback_company_tz=company_tz)

        # 1. Roster entries (company-scoped on BOTH ShiftPlanEntry and ShiftPlan; PG enum safe via cast)
        roster_by_emp_date: Dict[Tuple[uuid.UUID, date], ShiftPlanEntry] = {}
        if cid:
            roster_stmt = (
                select(ShiftPlanEntry)
                .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                .where(
                    and_(
                        ShiftPlanEntry.company_id == cid,
                        ShiftPlan.company_id == cid,
                        ShiftPlanEntry.employee_id.in_(emp_ids),
                        ShiftPlanEntry.shift_date >= start_date,
                        ShiftPlanEntry.shift_date <= end_date,
                        cast(ShiftPlanEntry.approval_status, String) == EntryApprovalStatus.APPROVED.value,
                        cast(ShiftPlan.status, String) == ShiftPlanStatus.PUBLISHED.value,
                    )
                )
                .order_by(ShiftPlanEntry.is_published_active.desc(), ShiftPlan.published_at.desc())
            )
            for entry in (await self.db.execute(roster_stmt)).scalars().all():
                roster_by_emp_date.setdefault((entry.employee_id, entry.shift_date), entry)

        # 2. Effective-dated assignments
        assign_by_emp: Dict[uuid.UUID, List[EmployeeShiftAssignment]] = {}
        if cid:
            assign_stmt = (
                select(EmployeeShiftAssignment)
                .where(
                    and_(
                        EmployeeShiftAssignment.company_id == cid,
                        EmployeeShiftAssignment.employee_id.in_(emp_ids),
                        EmployeeShiftAssignment.effective_from <= end_date,
                        or_(
                            EmployeeShiftAssignment.effective_to.is_(None),
                            EmployeeShiftAssignment.effective_to >= start_date,
                        ),
                    )
                )
                .order_by(EmployeeShiftAssignment.effective_from.desc())
            )
            for a in (await self.db.execute(assign_stmt)).scalars().all():
                assign_by_emp.setdefault(a.employee_id, []).append(a)

        # 3. Shifts (strictly company-scoped) + ShiftVersions
        shifts_by_id: Dict[uuid.UUID, Shift] = {}
        shifts_by_name: Dict[str, Shift] = {}
        default_shift: Shift | None = None
        versions_by_shift: Dict[uuid.UUID, List[ShiftVersion]] = {}

        if cid:
            all_shifts = list(
                (
                    await self.db.execute(
                        select(Shift).where(
                            and_(
                                Shift.company_id == cid,
                                Shift.deleted_at.is_(None),
                            )
                        )
                    )
                )
                .scalars()
                .all()
            )
            for s in all_shifts:
                shifts_by_id[s.id] = s
                if s.name:
                    shifts_by_name.setdefault(s.name.strip().lower(), s)
                if s.is_default and s.is_active and default_shift is None:
                    default_shift = s

            shift_ids = list(shifts_by_id.keys())
            if shift_ids:
                try:
                    async with self.db.begin_nested():
                        ver_rows = (
                            await self.db.execute(
                                select(ShiftVersion)
                                .where(
                                    and_(
                                        ShiftVersion.company_id == cid,
                                        ShiftVersion.shift_id.in_(shift_ids),
                                    )
                                )
                                .order_by(ShiftVersion.effective_from.desc(), ShiftVersion.version_number.desc())
                            )
                        ).scalars().all()
                    for v in ver_rows:
                        versions_by_shift.setdefault(v.shift_id, []).append(v)
                except Exception:
                    pass

        # 4. Holidays (non-archived, including recurring projections) & Optional Holiday Selections
        all_holidays: List[HolidayCalendar] = []
        approved_opt_ids_by_emp: Dict[uuid.UUID, set[uuid.UUID]] = {}
        if cid:
            hol_stmt = select(HolidayCalendar).where(
                and_(
                    HolidayCalendar.company_id == cid,
                    HolidayCalendar.is_archived == False,  # noqa: E712
                    or_(
                        and_(
                            HolidayCalendar.holiday_date >= start_date,
                            HolidayCalendar.holiday_date <= end_date,
                        ),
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
                    opt_rows = (
                        await self.db.execute(
                            select(
                                EmployeeOptionalHolidaySelection.employee_id,
                                EmployeeOptionalHolidaySelection.holiday_id,
                            ).where(
                                and_(
                                    EmployeeOptionalHolidaySelection.company_id == cid,
                                    EmployeeOptionalHolidaySelection.employee_id.in_(emp_ids),
                                    EmployeeOptionalHolidaySelection.status == "APPROVED",
                                )
                            )
                        )
                    ).all()
                for emp_id, hol_id in opt_rows:
                    approved_opt_ids_by_emp.setdefault(emp_id, set()).add(hol_id)
            except Exception:
                pass

        # 5. Approved leaves
        leaves_by_emp: Dict[uuid.UUID, set[date]] = {}
        try:
            from app.models.leave import LeaveRequest

            leave_stmt = select(
                LeaveRequest.employee_id, LeaveRequest.start_date, LeaveRequest.end_date
            ).where(
                and_(
                    LeaveRequest.employee_id.in_(emp_ids),
                    func.upper(LeaveRequest.status) == "APPROVED",
                    LeaveRequest.start_date <= end_date,
                    LeaveRequest.end_date >= start_date,
                )
            )
            for emp_id, l_start, l_end in (await self.db.execute(leave_stmt)).all():
                bucket = leaves_by_emp.setdefault(emp_id, set())
                cur = max(l_start, start_date)
                fin = min(l_end, end_date)
                while cur <= fin:
                    bucket.add(cur)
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
            att_rows = (
                await self.db.execute(
                    select(Attendance).where(
                        and_(
                            Attendance.company_id == cid,
                            Attendance.employee_id.in_(emp_ids),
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

        # Precompute target years in range for recurring holiday projection
        years_in_range = list(range(start_date.year, end_date.year + 1))

        # Resolve each employee across each date uniformly
        output: Dict[uuid.UUID, List[ResolvedShift]] = {}
        for emp in employees:
            tz = tz_by_emp[emp.id]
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

            emp_leaves = leaves_by_emp.get(emp.id, set())
            emp_assigns = assign_by_emp.get(emp.id, [])

            legacy_shift_obj: Shift | None = None
            if emp.shift_id and emp.shift_id in shifts_by_id:
                legacy_shift_obj = shifts_by_id[emp.shift_id]
            elif emp.shift and emp.shift.strip().lower() in shifts_by_name:
                legacy_shift_obj = shifts_by_name[emp.shift.strip().lower()]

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
                    emp_results.append(
                        ResolvedShift(
                            shift_id=finalized_att.shift_id,
                            shift_name=finalized_att.shift_name or "Recorded Shift",
                            source="historical_attendance",
                            business_date=d,
                            start_dt=start_dt,
                            end_dt=end_dt,
                            is_overnight=end_dt.date() > start_dt.date(),
                            grace_period_mins=DEFAULT_GRACE_PERIOD_MINS,
                            break_duration_mins=break_mins,
                            scheduled_gross_hours=gross,
                            scheduled_net_hours=net,
                            is_off=bool(finalized_att.is_off_day_work),
                            off_reason=None,
                            is_holiday=is_hol,
                            holiday_name=hol_name,
                            night_shift=end_dt.date() > start_dt.date(),
                            night_premium_percent=0.0,
                            working_days=list(DEFAULT_WORKING_DAYS),
                            is_holiday_work_override=bool(finalized_att.is_holiday_work),
                            work_location=emp.work_location,
                        )
                    )
                    continue

                roster_entry = roster_by_emp_date.get((emp.id, d))

                # Resolve baseline shift config (assignment -> legacy -> company default)
                base_source: ShiftSource = "fallback"
                base_shift: Shift | None = None

                matching_assign = next(
                    (
                        a
                        for a in emp_assigns
                        if a.effective_from <= d and (a.effective_to is None or a.effective_to >= d)
                    ),
                    None,
                )
                if matching_assign is not None and matching_assign.shift_id in shifts_by_id:
                    base_shift = shifts_by_id[matching_assign.shift_id]
                    base_source = "assignment"
                elif legacy_shift_obj is not None:
                    base_shift = legacy_shift_obj
                    base_source = "company_shifts"
                elif default_shift is not None:
                    base_shift = default_shift
                    base_source = "company_default"

                base_cfg = self._select_effective_config(base_shift, versions_by_shift, d) if base_shift else None

                # Tier 2 & 3: Mandatory Holiday vs Approved Holiday-Working Override
                if d in emp_holidays_mandatory:
                    hol_name = emp_holidays_mandatory[d]
                    if (
                        roster_entry is not None
                        and roster_entry.is_override
                        and roster_entry.shift_type not in _ROSTER_OFF_TYPES
                    ):
                        emp_results.append(
                            self._resolve_roster_entry(
                                roster_entry,
                                emp,
                                d,
                                tz,
                                shifts_by_id,
                                versions_by_shift,
                                base_cfg,
                                is_holiday=True,
                                holiday_name=hol_name,
                                is_off_override=False,
                                off_reason_override=None,
                                is_holiday_work_override=True,
                                comp_settings=comp_settings,
                            )
                        )
                    else:
                        # Holiday wins over normal shift/assignment/roster; preserve base timings for display
                        emp_results.append(
                            self._build_from_config_or_fallback(
                                base_cfg,
                                base_source if base_cfg else "fallback",
                                emp,
                                d,
                                tz,
                                is_off=True,
                                off_reason="holiday",
                                is_holiday=True,
                                holiday_name=hol_name,
                                comp_settings=comp_settings,
                            )
                        )
                    continue

                # Tier 4: Approved Leave
                if d in emp_leaves:
                    emp_results.append(
                        self._build_from_config_or_fallback(
                            base_cfg,
                            base_source if base_cfg else "fallback",
                            emp,
                            d,
                            tz,
                            is_off=True,
                            off_reason="leave",
                            is_holiday=False,
                            holiday_name=None,
                            comp_settings=comp_settings,
                        )
                    )
                    continue

                # Tier 6 (optional holiday selection) when NOT explicitly overridden by working override roster
                if d in emp_holidays_optional and not (
                    roster_entry is not None and roster_entry.is_override and roster_entry.shift_type not in _ROSTER_OFF_TYPES
                ):
                    hol_name = emp_holidays_optional[d]
                    emp_results.append(
                        self._build_from_config_or_fallback(
                            base_cfg,
                            base_source if base_cfg else "fallback",
                            emp,
                            d,
                            tz,
                            is_off=True,
                            off_reason="holiday",
                            is_holiday=True,
                            holiday_name=hol_name,
                            is_optional_holiday=True,
                            comp_settings=comp_settings,
                        )
                    )
                    continue

                # Tier 5: Published & Approved Roster Entry
                if roster_entry is not None:
                    emp_results.append(
                        self._resolve_roster_entry(
                            roster_entry,
                            emp,
                            d,
                            tz,
                            shifts_by_id,
                            versions_by_shift,
                            base_cfg,
                            is_holiday=(roster_entry.shift_type == ShiftType.HOLIDAY),
                            holiday_name=None,
                            is_off_override=None,
                            off_reason_override=None,
                            is_holiday_work_override=bool(roster_entry.is_override),
                            comp_settings=comp_settings,
                        )
                    )
                    continue

                # Tier 7 / 8 / 9 / 10: Assignment / Legacy Shift / Company Default / CompanySettings Fallback
                weekday_abbr = d.strftime("%a")
                working_days = (
                    base_cfg.working_days
                    if base_cfg is not None
                    else self._fallback_working_days(comp_settings)
                )
                is_weekly_off = weekday_abbr not in working_days
                emp_results.append(
                    self._build_from_config_or_fallback(
                        base_cfg,
                        base_source if base_cfg else "fallback",
                        emp,
                        d,
                        tz,
                        is_off=is_weekly_off,
                        off_reason="weekly_off" if is_weekly_off else None,
                        is_holiday=False,
                        holiday_name=None,
                        comp_settings=comp_settings,
                    )
                )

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

        # Pass 1: Prefer a working shift whose core [start_dt, end_dt] actively contains check_time_utc
        for resolved in candidates:
            if not resolved.is_off and is_time_in_window(check_time_utc, resolved.start_dt, resolved.end_dt):
                return resolved, resolved.business_date

        # Pass 2: Any shift (including off-day / holiday) whose core [start_dt, end_dt] contains check_time_utc
        for resolved in candidates:
            if is_time_in_window(check_time_utc, resolved.start_dt, resolved.end_dt):
                return resolved, resolved.business_date

        # Pass 3: Check-in/out window [start - 120m, end + 240m], working shifts first, closest start_dt
        in_window = [
            resolved
            for resolved in candidates
            if is_time_in_window(
                check_time_utc,
                checkin_window_start(resolved.start_dt, 120),
                checkout_window_end(resolved.end_dt, 240),
            )
        ]
        if in_window:
            in_window.sort(
                key=lambda r: (
                    r.is_off,
                    abs(elapsed_seconds(r.start_dt, check_time_utc)),
                )
            )
            best = in_window[0]
            return best, best.business_date

        # Pass 4: Fallback to local calendar date
        for resolved in candidates:
            if resolved.business_date == center_date:
                return resolved, center_date

        fallback = await self.resolve_for_date(employee, center_date, tz, respect_finalized_attendance=False)
        return fallback, center_date

    def evaluate_checkin(self, resolved: ResolvedShift, check_in_utc: datetime) -> CheckinEval:
        """Evaluate check-in against resolved shift rules in UTC (DST-safe)."""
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
    ) -> CheckoutEval:
        """Evaluate check-out using UTC-elapsed time (accurate across DST transitions)."""
        gross_hours = max(0.0, elapsed_seconds(check_in_utc, check_out_utc) / 3600.0)

        if resolved.is_off:
            return CheckoutEval(
                working_hours=round(gross_hours, 2),
                is_early_checkout=False,
                early_minutes=0,
                overtime_hours=0.0,
            )

        from app.core.config import settings

        if logged_break_hours > 0:
            effective_break = logged_break_hours
        elif gross_hours >= settings.ATTENDANCE_AUTO_BREAK_MIN_GROSS_HOURS:
            effective_break = resolved.break_duration_mins / 60.0
        else:
            effective_break = 0.0

        working_hours = max(0.0, gross_hours - effective_break)
        overtime_hours = max(0.0, round(working_hours - resolved.scheduled_net_hours, 2))

        expected_end_utc = to_utc(resolved.end_dt)
        out_utc = to_utc(check_out_utc)
        is_early = out_utc < expected_end_utc
        early_minutes = max(0, int(elapsed_seconds(out_utc, expected_end_utc) / 60)) if is_early else 0

        return CheckoutEval(
            working_hours=round(working_hours, 2),
            is_early_checkout=is_early,
            early_minutes=early_minutes,
            overtime_hours=round(overtime_hours, 2),
        )

    # --- Internal Helpers ---

    def _select_effective_config(
        self,
        shift: Shift,
        versions_by_shift: Dict[uuid.UUID, List[ShiftVersion]],
        business_date: date,
    ) -> _EffectiveShiftConfig:
        ver_list = versions_by_shift.get(shift.id) or []
        chosen: ShiftVersion | None = None
        for v in ver_list:
            if v.effective_from <= business_date and (v.effective_to is None or v.effective_to >= business_date):
                chosen = v
                break

        if chosen is not None:
            return _EffectiveShiftConfig(
                shift_id=shift.id,
                name=chosen.name,
                start_time=chosen.start_time,
                end_time=chosen.end_time,
                is_overnight=bool(chosen.is_overnight or (chosen.end_time < chosen.start_time)),
                grace_period_minutes=int(chosen.grace_period_minutes),
                break_duration_minutes=int(chosen.break_duration_minutes),
                is_night_shift=bool(chosen.is_night_shift),
                night_premium_percent=float(chosen.night_premium_percent or 0.0),
                working_days=_normalize_working_days(chosen.working_days),
                version_number=chosen.version_number,
            )

        return _EffectiveShiftConfig(
            shift_id=shift.id,
            name=shift.name,
            start_time=shift.start_time,
            end_time=shift.end_time,
            is_overnight=bool(shift.is_overnight or (shift.end_time < shift.start_time)),
            grace_period_minutes=int(shift.grace_period_minutes),
            break_duration_minutes=int(shift.break_duration_minutes),
            is_night_shift=bool(shift.is_night_shift),
            night_premium_percent=float(shift.night_premium_percent or 0.0),
            working_days=_normalize_working_days(shift.working_days),
            version_number=getattr(shift, "version", None),
        )

    def _resolve_roster_entry(
        self,
        entry: ShiftPlanEntry,
        employee: Employee,
        business_date: date,
        tz: ZoneInfo,
        shifts_by_id: Dict[uuid.UUID, Shift],
        versions_by_shift: Dict[uuid.UUID, List[ShiftVersion]],
        base_cfg: _EffectiveShiftConfig | None,
        *,
        is_holiday: bool,
        holiday_name: str | None,
        is_off_override: bool | None,
        off_reason_override: OffReason | None,
        is_holiday_work_override: bool,
        comp_settings: CompanySettings | None,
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
        shift_cfg = self._select_effective_config(linked_shift, versions_by_shift, business_date) if linked_shift else base_cfg

        start_t = entry.start_time or (shift_cfg.start_time if shift_cfg else FALLBACK_SHIFT_START)
        end_t = entry.end_time or (shift_cfg.end_time if shift_cfg else FALLBACK_SHIFT_END)
        is_overnight = end_t < start_t

        break_mins = (
            int(entry.break_duration_minutes)
            if entry.break_duration_minutes is not None
            else (shift_cfg.break_duration_minutes if shift_cfg else DEFAULT_BREAK_MINUTES)
        )
        grace_mins = shift_cfg.grace_period_minutes if shift_cfg else DEFAULT_GRACE_PERIOD_MINS
        night_shift = bool(
            (shift_cfg.is_night_shift if shift_cfg else False)
            or entry.shift_type == ShiftType.NIGHT
            or is_overnight
        )
        night_premium = shift_cfg.night_premium_percent if shift_cfg else 0.0
        working_days = shift_cfg.working_days if shift_cfg else self._fallback_working_days(comp_settings)

        start_dt = shift_start_datetime(business_date, start_t, tz)
        end_dt = shift_end_datetime(business_date, start_t, end_t, is_overnight, tz)
        gross_hours = round(max(0.0, elapsed_seconds(start_dt, end_dt) / 3600.0), 2)
        net_hours = round(max(0.0, gross_hours - (break_mins / 60.0)), 2)

        shift_name = (
            shift_cfg.name
            if linked_shift is not None and shift_cfg is not None
            else (
                shift_cfg.name
                if shift_cfg is not None and not is_off_type and entry.shift_type == ShiftType.DAY and not entry.start_time
                else f"Roster: {entry.shift_type.value}"
            )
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
            working_days=working_days,
            is_holiday_work_override=is_holiday_work_override,
            shift_version=shift_cfg.version_number if shift_cfg else None,
            work_location=entry.work_location or employee.work_location,
        )

    def _fallback_working_days(self, comp_settings: CompanySettings | None) -> List[str]:
        if comp_settings and getattr(comp_settings, "working_days", None):
            return _normalize_working_days(comp_settings.working_days)
        return list(DEFAULT_WORKING_DAYS)

    def _build_from_config_or_fallback(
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
                break_duration_mins=cfg.break_duration_minutes,
                scheduled_gross_hours=gross_hours,
                scheduled_net_hours=net_hours,
                is_off=is_off,
                off_reason=off_reason,
                is_holiday=is_holiday,
                holiday_name=holiday_name,
                night_shift=cfg.is_night_shift,
                night_premium_percent=cfg.night_premium_percent,
                working_days=cfg.working_days,
                is_optional_holiday=is_optional_holiday,
                shift_version=cfg.version_number,
                work_location=employee.work_location,
            )

        start_t = FALLBACK_SHIFT_START
        end_t = FALLBACK_SHIFT_END
        if comp_settings:
            try:
                if comp_settings.office_start_time:
                    start_t = parse_time_str(comp_settings.office_start_time)
                if comp_settings.office_end_time:
                    end_t = parse_time_str(comp_settings.office_end_time)
            except InvalidTimeFormatError:
                start_t, end_t = FALLBACK_SHIFT_START, FALLBACK_SHIFT_END

        is_overnight = end_t < start_t
        start_dt = shift_start_datetime(business_date, start_t, tz)
        end_dt = shift_end_datetime(business_date, start_t, end_t, is_overnight, tz)
        gross_hours = round(max(0.0, elapsed_seconds(start_dt, end_dt) / 3600.0), 2)
        net_hours = round(max(0.0, gross_hours - (DEFAULT_BREAK_MINUTES / 60.0)), 2)
        working_days = self._fallback_working_days(comp_settings)

        return ResolvedShift(
            shift_id=None,
            shift_name="General Shift (Fallback)",
            source="fallback",
            business_date=business_date,
            start_dt=start_dt,
            end_dt=end_dt,
            is_overnight=is_overnight,
            grace_period_mins=DEFAULT_GRACE_PERIOD_MINS,
            break_duration_mins=DEFAULT_BREAK_MINUTES,
            scheduled_gross_hours=gross_hours,
            scheduled_net_hours=net_hours,
            is_off=is_off,
            off_reason=off_reason,
            is_holiday=is_holiday,
            holiday_name=holiday_name,
            night_shift=is_overnight,
            night_premium_percent=0.0,
            working_days=working_days,
            is_optional_holiday=is_optional_holiday,
            work_location=employee.work_location,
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
