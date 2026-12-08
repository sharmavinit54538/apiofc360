"""Bulk Attendance, Leave, Holiday, Regularization & Comp-Off Integration for Payroll (P-09 / P-12)."""

from __future__ import annotations

import calendar
from datetime import date, timedelta
from decimal import Decimal
import logging
from typing import Any, Optional
import uuid

from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.attendance.models.attendance import Attendance
from app.models.calendar.holiday import HolidayCalendar
from app.models.core_modules import AttendanceRegularizationRequest, Holiday
from app.models.employee import Employee
from app.models.leave import CompOffLedger, LeaveRequest
from app.models.payroll import OvertimeEntry, PayrollAttendanceInput, StatutoryComplianceConfig
from app.services.payroll.bulk_membership import bulk_membership
from app.services.payroll.money import as_decimal, rupees_to_paise

logger = logging.getLogger(__name__)

_UNPAID_LEAVE_TOKENS = ("lop", "loss of pay", "unpaid", "lwp", "without pay", "leave without pay")


async def _table_available(session: AsyncSession, table_name: str) -> bool:
    """Return True if table exists; fast-path True for PostgreSQL, inspect for SQLite test subsets."""
    bind = session.get_bind()
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect_name != "sqlite":
        return True
    try:
        return bool(await session.run_sync(lambda sync_s: inspect(sync_s.connection()).has_table(table_name)))
    except Exception:
        return False


def _is_unpaid_leave_type(leave_type: Optional[str]) -> bool:
    clean = str(leave_type or "").strip().lower()
    return any(tok in clean for tok in _UNPAID_LEAVE_TOKENS)


def _date_range(start_d: date, end_d: date):
    cur = start_d
    while cur <= end_d:
        yield cur
        cur += timedelta(days=1)


class AttendanceIntegrationService:
    """Computes policy-driven attendance snapshots in bulk (zero N+1 queries)."""

    @classmethod
    async def resolve_period_attendance_bulk(
        cls,
        session: AsyncSession,
        *,
        company_id: Optional[uuid.UUID],
        employee_ids: list[uuid.UUID],
        period_month: int,
        period_year: int,
        period_start: date,
        period_end: date,
        joining_dates: dict[uuid.UUID, Optional[date]],
        exit_dates: dict[uuid.UUID, Optional[date]],
        suspension_flags: dict[uuid.UUID, bool],
        config: Optional[StatutoryComplianceConfig] = None,
        company_hr_settings: Optional[dict[str, Any]] = None,
    ) -> dict[uuid.UUID, dict[str, Any]]:
        """Bulk-load attendance, approved leaves, holidays, regularizations, OT, and inputs."""
        if not employee_ids:
            return {}

        hr_cfg = company_hr_settings if isinstance(company_hr_settings, dict) else {}
        lop_basis = str(getattr(config, "lop_basis", None) or "CALENDAR_DAYS").upper()
        period_days = (
            (period_end - period_start).days + 1
            if period_start and period_end and period_end >= period_start
            else calendar.monthrange(period_year, period_month)[1]
        )

        # Configure weekly off weekday indices (Python weekday: 0=Mon..6=Sun)
        raw_weekoffs = hr_cfg.get("weekly_off_weekdays")
        if isinstance(raw_weekoffs, (list, tuple)) and raw_weekoffs:
            weekoff_weekdays = {int(x) % 7 for x in raw_weekoffs}
        else:
            # Standard 5-day corporate default unless policy marks Saturday working
            six_day = str(hr_cfg.get("working_days") or "").lower() in {"6", "6_days", "mon_sat"}
            weekoff_weekdays = {6} if six_day else {5, 6}

        # 1. Explicit HR-entered / synced PayrollAttendanceInput rows (1 bulk query)
        att_inputs_by_emp: dict[uuid.UUID, PayrollAttendanceInput] = {}
        if await _table_available(session, "payroll_attendance_inputs"):
            stmt = select(PayrollAttendanceInput).where(
                bulk_membership(session, PayrollAttendanceInput.employee_id, employee_ids),
                PayrollAttendanceInput.period_month == period_month,
                PayrollAttendanceInput.period_year == period_year,
            )
            if company_id is not None:
                stmt = stmt.where(PayrollAttendanceInput.company_id == company_id)
            for row in (await session.execute(stmt)).scalars().all():
                att_inputs_by_emp[row.employee_id] = row

        # 2. Daily biometric / face Attendance logs (1 bulk query)
        att_by_emp: dict[uuid.UUID, dict[date, Attendance]] = {}
        if await _table_available(session, "attendances"):
            stmt = (
                select(Attendance)
                .options(
                    load_only(
                        Attendance.id,
                        Attendance.employee_id,
                        Attendance.company_id,
                        Attendance.date,
                        Attendance.status,
                        Attendance.verified,
                        Attendance.attendance_state,
                        Attendance.is_late,
                        Attendance.late_minutes,
                        Attendance.is_early_checkout,
                        Attendance.early_minutes,
                        Attendance.working_hours,
                        Attendance.overtime_hours,
                    )
                )
                .where(
                    bulk_membership(session, Attendance.employee_id, employee_ids),
                    Attendance.date >= period_start,
                    Attendance.date <= period_end,
                )
            )
            if company_id is not None:
                stmt = stmt.where(Attendance.company_id == company_id)
            for row in (await session.execute(stmt)).scalars().all():
                att_by_emp.setdefault(row.employee_id, {})[row.date] = row

        # 3. Approved AttendanceRegularizationRequest overrides (1 bulk query)
        reg_by_emp: dict[uuid.UUID, set[date]] = {}
        if await _table_available(session, "attendance_regularization_requests"):
            stmt = select(AttendanceRegularizationRequest).where(
                bulk_membership(session, AttendanceRegularizationRequest.employee_id, employee_ids),
                AttendanceRegularizationRequest.request_date >= period_start,
                AttendanceRegularizationRequest.request_date <= period_end,
                AttendanceRegularizationRequest.status == "APPROVED",
            )
            if company_id is not None:
                stmt = stmt.where(AttendanceRegularizationRequest.company_id == company_id)
            for row in (await session.execute(stmt)).scalars().all():
                reg_by_emp.setdefault(row.employee_id, set()).add(row.request_date)

        # 4. Approved LeaveRequest rows overlapping the period (1 bulk query)
        leaves_by_emp: dict[uuid.UUID, list[LeaveRequest]] = {}
        if await _table_available(session, "leave_requests"):
            stmt = select(LeaveRequest).where(
                bulk_membership(session, LeaveRequest.employee_id, employee_ids),
                LeaveRequest.status == "APPROVED",
                LeaveRequest.start_date <= period_end,
                LeaveRequest.end_date >= period_start,
            )
            for row in (await session.execute(stmt)).scalars().all():
                leaves_by_emp.setdefault(row.employee_id, []).append(row)

        # 5. Public holidays (1 query each only if table exists)
        holiday_dates: set[date] = set()
        if await _table_available(session, "holidays"):
            stmt = select(Holiday.holiday_date).where(
                Holiday.holiday_date >= period_start,
                Holiday.holiday_date <= period_end,
            )
            if company_id is not None:
                stmt = stmt.where((Holiday.company_id == company_id) | (Holiday.company_id.is_(None)))
            for hd in (await session.execute(stmt)).scalars().all():
                if hd is not None:
                    holiday_dates.add(hd)
        if await _table_available(session, "holiday_calendar"):
            stmt = select(HolidayCalendar.holiday_date).where(
                HolidayCalendar.holiday_date >= period_start,
                HolidayCalendar.holiday_date <= period_end,
                HolidayCalendar.is_archived == False,  # noqa: E712
                HolidayCalendar.is_optional == False,  # noqa: E712
            )
            if company_id is not None:
                stmt = stmt.where((HolidayCalendar.company_id == company_id) | (HolidayCalendar.company_id.is_(None)))
            for hd in (await session.execute(stmt)).scalars().all():
                if hd is not None:
                    holiday_dates.add(hd)

        # 6. Approved Overtime hours & Comp-Off (2 bulk queries)
        ot_hours_by_emp: dict[uuid.UUID, Decimal] = {}
        if await _table_available(session, "overtime_entries"):
            stmt = select(OvertimeEntry).where(
                bulk_membership(session, OvertimeEntry.employee_id, employee_ids),
                OvertimeEntry.period_month == period_month,
                OvertimeEntry.period_year == period_year,
                OvertimeEntry.status.in_(("APPROVED", "PUSHED")),
            )
            if company_id is not None:
                stmt = stmt.where(OvertimeEntry.company_id == company_id)
            for row in (await session.execute(stmt)).scalars().all():
                ot_hours_by_emp[row.employee_id] = (
                    ot_hours_by_emp.get(row.employee_id, Decimal("0")) + as_decimal(row.ot_hours or 0)
                )

        comp_off_days_by_emp: dict[uuid.UUID, Decimal] = {}
        if await _table_available(session, "comp_off_ledgers"):
            stmt = select(CompOffLedger).where(
                bulk_membership(session, CompOffLedger.employee_id, employee_ids),
                CompOffLedger.worked_date >= period_start,
                CompOffLedger.worked_date <= period_end,
                CompOffLedger.status.in_(("AVAILABLE", "AVAILED", "ENCASHED")),
            )
            if company_id is not None:
                stmt = stmt.where(CompOffLedger.company_id == company_id)
            for row in (await session.execute(stmt)).scalars().all():
                comp_off_days_by_emp[row.employee_id] = (
                    comp_off_days_by_emp.get(row.employee_id, Decimal("0")) + as_decimal(row.credit_days or 0)
                )

        # Preload roster policies + per-employee ShiftService schedule resolution (R01/R23/R24)
        resolved_shifts_by_emp: dict[uuid.UUID, dict[date, Any]] = {}
        period_default_weekoffs: set[int] = set(weekoff_weekdays)
        if company_id is not None and employee_ids:
            try:
                from app.attendance.services.roster_compliance_service import get_effective_roster_policy
                from app.attendance.services.shift_service import ShiftService

                org_policy = await get_effective_roster_policy(session, company_id)
                if org_policy.default_weekly_off_days:
                    period_default_weekoffs = set(org_policy.default_weekly_off_days)
                    if not isinstance(raw_weekoffs, (list, tuple)) or not raw_weekoffs:
                        weekoff_weekdays = set(org_policy.default_weekly_off_days)

                emp_stmt = select(Employee).where(
                    bulk_membership(session, Employee.id, employee_ids),
                    Employee.company_id == company_id,
                )
                loaded_employees = list((await session.execute(emp_stmt)).scalars().all())
                if loaded_employees and await _table_available(session, "shifts"):
                    raw_resolved = await ShiftService(session).resolve_for_employees_range(
                        company_id=company_id,
                        employees=loaded_employees,
                        start_date=period_start,
                        end_date=period_end,
                        respect_finalized_attendance=False,
                    )
                    resolved_shifts_by_emp = {
                        eid: {rs.business_date: rs for rs in rs_list}
                        for eid, rs_list in raw_resolved.items()
                    }
            except Exception as roster_exc:
                logger.debug("AttendanceIntegrationService roster resolution fallback: %s", roster_exc)

        late_deduction_enabled = bool(hr_cfg.get("late_deduction_enabled", False))
        late_grace_count = int(hr_cfg.get("late_grace_count", 3) or 0)
        lates_per_half_day = int(hr_cfg.get("lates_per_half_day", 3) or 3)
        early_deduction_enabled = bool(hr_cfg.get("early_departure_deduction_enabled", False))

        scheduled_working_days = sum(
            1
            for d in _date_range(period_start, period_end)
            if d.weekday() not in weekoff_weekdays and d not in holiday_dates
        )
        if lop_basis == "FIXED_30":
            basis_days = 30
        elif lop_basis == "SCHEDULED_WORKING_DAYS" and scheduled_working_days > 0:
            basis_days = scheduled_working_days
        else:
            basis_days = period_days

        result: dict[uuid.UUID, dict[str, Any]] = {}
        for emp_id in employee_ids:
            j_date = joining_dates.get(emp_id)
            e_date = exit_dates.get(emp_id)
            is_suspended = bool(suspension_flags.get(emp_id, False))
            resolved_by_date = resolved_shifts_by_emp.get(emp_id) or {}

            eff_start = max(period_start, j_date) if j_date and j_date > period_start else period_start
            eff_end = min(period_end, e_date) if e_date and e_date < period_end else period_end
            if eff_end < eff_start:
                eligible_calendar_days = 0
            else:
                eligible_calendar_days = (eff_end - eff_start).days + 1

            # Non-employed proration LOP (before joining or after exit)
            outside_employment_days = max(0, period_days - eligible_calendar_days)

            if resolved_by_date:
                emp_scheduled_working_days = sum(
                    1
                    for d in _date_range(period_start, period_end)
                    if resolved_by_date.get(d) is not None
                    and not resolved_by_date[d].is_holiday
                    and not (
                        resolved_by_date[d].is_off
                        and resolved_by_date[d].off_reason in {"WEEKLY_OFF", "OFF", "PRE_JOINING", "POST_EXIT", "INACTIVE"}
                    )
                )
            else:
                emp_scheduled_working_days = scheduled_working_days

            if lop_basis == "FIXED_30":
                emp_basis_days = 30
            elif lop_basis == "SCHEDULED_WORKING_DAYS" and emp_scheduled_working_days > 0:
                emp_basis_days = emp_scheduled_working_days
            else:
                emp_basis_days = basis_days

            explicit_input = att_inputs_by_emp.get(emp_id)
            daily_map = att_by_emp.get(emp_id, {})
            approved_regs = reg_by_emp.get(emp_id, set())
            emp_leaves = leaves_by_emp.get(emp_id, [])
            ot_hours = ot_hours_by_emp.get(emp_id, Decimal("0"))
            comp_off_days = comp_off_days_by_emp.get(emp_id, Decimal("0"))

            # Build leave lookup by date (paid vs unpaid; no double deductions)
            leave_day_kind: dict[date, str] = {}
            for lv in emp_leaves:
                kind = "UNPAID_LEAVE" if _is_unpaid_leave_type(lv.leave_type) else "PAID_LEAVE"
                # Handle half-day leave scalar if total_days == 0.5 on single day
                is_half_lv = lv.start_date == lv.end_date and as_decimal(lv.total_days) == Decimal("0.5")
                for d in _date_range(max(eff_start, lv.start_date), min(eff_end, lv.end_date)):
                    # Prefer explicit half-day tag if half
                    if is_half_lv:
                        leave_day_kind[d] = f"HALF_{kind}"
                    elif d not in leave_day_kind or leave_day_kind[d].startswith("HALF_"):
                        leave_day_kind[d] = kind

            present_days = Decimal("0")
            half_days = Decimal("0")
            paid_leave_days = Decimal("0")
            unpaid_leave_days = Decimal("0")
            absent_days = Decimal("0")
            weekly_off_days = Decimal("0")
            holiday_days = Decimal("0")
            scheduled_night_days = 0
            missing_attendance_days = 0
            late_days = 0
            early_checkout_days = 0

            if eff_end >= eff_start:
                for d in _date_range(eff_start, eff_end):
                    r_shift = resolved_by_date.get(d)
                    if r_shift is not None:
                        if r_shift.night_shift:
                            scheduled_night_days += 1
                        if r_shift.is_holiday and not r_shift.is_holiday_work_override:
                            holiday_days += Decimal("1")
                            continue
                        if r_shift.is_off and r_shift.off_reason in {"WEEKLY_OFF", "OFF"}:
                            weekly_off_days += Decimal("1")
                            continue
                    else:
                        if d in holiday_dates:
                            holiday_days += Decimal("1")
                            continue
                        if d.weekday() in period_default_weekoffs:
                            weekly_off_days += Decimal("1")
                            continue

                    lv_kind = leave_day_kind.get(d)
                    if lv_kind == "PAID_LEAVE":
                        paid_leave_days += Decimal("1")
                        continue
                    if lv_kind == "UNPAID_LEAVE":
                        unpaid_leave_days += Decimal("1")
                        continue

                    att_row = daily_map.get(d)
                    if d in approved_regs:
                        present_days += Decimal("1")
                        continue

                    if att_row is not None:
                        st_upper = str(att_row.status or "").strip().upper()
                        if getattr(att_row, "is_late", False):
                            late_days += 1
                        if getattr(att_row, "is_early_checkout", False):
                            early_checkout_days += 1

                        if st_upper in {"ABSENT", "LOP", "UNPAID"}:
                            absent_days += Decimal("1")
                        elif st_upper in {"HALF_DAY", "HALF-DAY", "HALF DAY"}:
                            half_days += Decimal("1")
                            if lv_kind == "HALF_PAID_LEAVE":
                                paid_leave_days += Decimal("0.5")
                            elif lv_kind == "HALF_UNPAID_LEAVE":
                                unpaid_leave_days += Decimal("0.5")
                            else:
                                absent_days += Decimal("0.5")
                        else:
                            if lv_kind == "HALF_PAID_LEAVE":
                                present_days += Decimal("0.5")
                                paid_leave_days += Decimal("0.5")
                            elif lv_kind == "HALF_UNPAID_LEAVE":
                                present_days += Decimal("0.5")
                                unpaid_leave_days += Decimal("0.5")
                            else:
                                present_days += Decimal("1")
                    else:
                        # No punch & no full leave on a scheduled working day
                        if lv_kind == "HALF_PAID_LEAVE":
                            paid_leave_days += Decimal("0.5")
                            absent_days += Decimal("0.5")
                        elif lv_kind == "HALF_UNPAID_LEAVE":
                            unpaid_leave_days += Decimal("0.5")
                            absent_days += Decimal("0.5")
                        else:
                            missing_attendance_days += 1

            late_early_deduction_days = Decimal("0")
            if late_deduction_enabled and lates_per_half_day > 0 and late_days > late_grace_count:
                excess = late_days - late_grace_count
                late_early_deduction_days += Decimal(excess // lates_per_half_day) * Decimal("0.5")
            if early_deduction_enabled and early_checkout_days > late_grace_count:
                excess_early = early_checkout_days - late_grace_count
                late_early_deduction_days += Decimal(excess_early // max(1, lates_per_half_day)) * Decimal("0.5")

            has_daily_or_leave = bool(daily_map or emp_leaves or approved_regs)

            if explicit_input is not None:
                source = "PAYROLL_ATTENDANCE_INPUT"
                has_attendance_data = True
                raw_lop = as_decimal(explicit_input.lop_days or 0)
                if raw_lop < Decimal("0"):
                    raw_lop = Decimal("0")
                # Respect policy basis exactly as PayrollRunService historically expects
                # while keeping eligible-period mid-month join/exit bounds.
                max_period_basis = Decimal(str(emp_basis_days))
                if explicit_input.paid_days is not None and raw_lop == Decimal("0") and outside_employment_days == 0:
                    paid_days = min(max_period_basis, max(Decimal("0"), as_decimal(explicit_input.paid_days)))
                    lop_days = max(Decimal("0"), max_period_basis - paid_days)
                else:
                    effective_lop = min(max_period_basis, raw_lop + Decimal(outside_employment_days))
                    lop_days = effective_lop
                    paid_days = max(Decimal("0"), max_period_basis - effective_lop)
                input_arrears_paise = rupees_to_paise(explicit_input.arrears or 0)
                input_bonus_paise = rupees_to_paise(explicit_input.one_time_bonus or 0)
            elif has_daily_or_leave:
                source = "DAILY_ATTENDANCE_AND_LEAVE"
                has_attendance_data = True
                max_period_basis = Decimal(str(emp_basis_days))
                raw_lop = unpaid_leave_days + absent_days + late_early_deduction_days + Decimal(outside_employment_days)
                if is_suspended and bool(hr_cfg.get("unpaid_suspension_policy", True)):
                    raw_lop = max_period_basis
                lop_days = min(max_period_basis, max(Decimal("0"), raw_lop))
                paid_days = max(Decimal("0"), max_period_basis - lop_days)
                input_arrears_paise = 0
                input_bonus_paise = 0
            else:
                source = "NO_ATTENDANCE_DATA"
                has_attendance_data = False
                max_period_basis = Decimal(str(emp_basis_days))
                if is_suspended and bool(hr_cfg.get("unpaid_suspension_policy", True)):
                    lop_days = max_period_basis
                    paid_days = Decimal("0")
                else:
                    # Only deduct un-employed days outside joining/exit boundaries here;
                    # missing attendance policy validation determines if run blocks.
                    lop_days = min(max_period_basis, Decimal(outside_employment_days))
                    paid_days = max(Decimal("0"), max_period_basis - lop_days)
                input_arrears_paise = 0
                input_bonus_paise = 0

            result[emp_id] = {
                "source": source,
                "has_attendance_data": has_attendance_data,
                "lop_basis": lop_basis,
                "period_days": period_days,
                "basis_days": emp_basis_days,
                "scheduled_working_days": emp_scheduled_working_days,
                "scheduled_night_days": scheduled_night_days,
                "eligible_calendar_days": eligible_calendar_days,
                "outside_employment_days": outside_employment_days,
                "present_days": float(present_days),
                "half_days": float(half_days),
                "paid_leave_days": float(paid_leave_days),
                "unpaid_leave_days": float(unpaid_leave_days),
                "absent_days": float(absent_days),
                "weekly_off_days": float(weekly_off_days),
                "holiday_days": float(holiday_days),
                "missing_attendance_days": int(missing_attendance_days),
                "late_days": int(late_days),
                "early_checkout_days": int(early_checkout_days),
                "late_early_deduction_days": float(late_early_deduction_days),
                "approved_overtime_hours": float(ot_hours),
                "approved_regularization_days": len(approved_regs),
                "comp_off_days": float(comp_off_days),
                "paid_days": paid_days,
                "lop_days": lop_days,
                "input_arrears_paise": input_arrears_paise,
                "input_bonus_paise": input_bonus_paise,
                "is_suspended": is_suspended,
            }
        return result
