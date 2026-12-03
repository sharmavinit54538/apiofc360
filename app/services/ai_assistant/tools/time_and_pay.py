"""Read-only AI Assistant tools for Attendance, Leave & Payroll (Modules 5-7)."""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Optional

from sqlalchemy import and_, case, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.attendance.models.attendance import Attendance
from app.models.calendar.holiday import HolidayCalendar
from app.models.core_modules import Holiday
from app.models.employee import Employee
from app.models.employee_bank_account import EmployeeBankAccount
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.leave import CompOffLedger, LeaveRequest
from app.models.leave_balance import LeaveBalance
from app.models.onboarding import CompanySettings
from app.models.payroll import ComplianceObligation, PayCycle, PayrollRun, Payslip
from app.models.payroll_models import PaymentBatch, PaymentBatchItem, PayrollPeriod
from app.models.shift import EmployeeShiftAssignment, Shift
from app.models.shift_plan import EntryApprovalStatus, ShiftPlan, ShiftPlanEntry, ShiftPlanStatus, ShiftType
from app.services.ai_assistant.schemas import (
    AISecurityContextProtocol,
    AttendanceDailySummaryInput,
    AttendanceEmployeeHistoryInput,
    AttendanceListAbsentInput,
    AttendanceListLateInput,
    LeaveGetBalanceInput,
    LeaveListCurrentInput,
    LeaveListPendingInput,
    PayrollGetOwnPayslipsInput,
    PayrollGetRunStatusInput,
    PayrollListPendingPaymentsInput,
    ToolChart,
    ToolExecutionOutput,
    ToolTable,
)
from app.services.ai_assistant.tools import (
    SAFE_EMPLOYEE_COLUMNS,
    build_pagination,
    company_today,
    denied_output,
    emp_full_name,
    empty_output,
    format_local_time,
    mask_last4,
    ok_output,
    parse_uuid,
    resolve_hr_scope,
    resolve_target_employee,
    resolve_tz,
    to_company_local,
    validate_params,
)

_DEFAULT_WORKING_DAYS = {"Mon", "Tue", "Wed", "Thu", "Fri"}


def _normalize_working_days(raw: Any) -> set[str]:
    """Parse Shift.working_days (list) or CompanySettings.working_days (dict/list) into 3-letter weekday names."""
    if not raw:
        return set(_DEFAULT_WORKING_DAYS)
    if isinstance(raw, list):
        parsed = {str(d).strip()[:3].title() for d in raw if str(d).strip()}
        return parsed or set(_DEFAULT_WORKING_DAYS)
    if isinstance(raw, dict):
        if "days" in raw and isinstance(raw["days"], list):
            return _normalize_working_days(raw["days"])
        if "working_days" in raw and isinstance(raw["working_days"], list):
            return _normalize_working_days(raw["working_days"])
        parsed = {str(k).strip()[:3].title() for k, v in raw.items() if v}
        return parsed or set(_DEFAULT_WORKING_DAYS)
    return set(_DEFAULT_WORKING_DAYS)


async def evaluate_daily_attendance(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    *,
    target_date: Optional[date] = None,
    department: Optional[str] = None,
    scope: str,
    visible_ids: Optional[frozenset[uuid.UUID]],
) -> dict[str, Any]:
    """Evaluate attendance for all active employees in scope using batched queries (zero N+1).

    Priority order per employee when no check-in exists:
      1) Company/Branch Holiday -> holiday_or_off
      2) Published Roster OFF / Shift weekly off -> holiday_or_off
      3) Approved LeaveRequest covering target_date -> on_leave
      4) Otherwise -> absent
    """
    tz = resolve_tz(ctx)
    eval_date = target_date or company_today(ctx)
    tz_name = str(getattr(ctx, "company_timezone", None) or tz.key)

    emp_filters: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
        func.upper(Employee.status) == "ACTIVE",
        func.upper(Employee.employment_status).notin_(["EXITED", "TERMINATED"]),
        or_(Employee.joining_date <= eval_date, Employee.joining_date.is_(None)),
    ]
    if scope in ("team", "self"):
        id_list = list(visible_ids or frozenset())
        if not id_list:
            return {
                "date": eval_date.isoformat(),
                "timezone": tz_name,
                "total_active": 0,
                "total_scheduled": 0,
                "present": 0,
                "late": 0,
                "absent": 0,
                "on_leave": 0,
                "wfh": 0,
                "holiday_or_off": 0,
                "missing_checkout": 0,
                "records": [],
                "holiday_name": None,
            }
        emp_filters.append(Employee.id.in_(id_list))
    if department and department.strip().lower() not in {"", "all"}:
        emp_filters.append(func.lower(func.trim(Employee.department)) == department.strip().lower())

    employees = list(
        (
            await session.execute(
                select(Employee)
                .options(load_only(*SAFE_EMPLOYEE_COLUMNS))
                .where(and_(*emp_filters))
                .order_by(Employee.first_name.asc(), Employee.last_name.asc(), Employee.id.asc())
            )
        )
        .scalars()
        .all()
    )
    if not employees:
        return {
            "date": eval_date.isoformat(),
            "timezone": tz_name,
            "total_active": 0,
            "total_scheduled": 0,
            "present": 0,
            "late": 0,
            "absent": 0,
            "on_leave": 0,
            "wfh": 0,
            "holiday_or_off": 0,
            "missing_checkout": 0,
            "records": [],
            "holiday_name": None,
        }

    emp_ids = [e.id for e in employees]

    # 1. Holidays (Holiday + HolidayCalendar)
    h_rows = (
        await session.execute(
            select(Holiday.name).where(
                Holiday.holiday_date == eval_date,
                or_(Holiday.company_id == ctx.company_id, Holiday.company_id.is_(None)),
            )
        )
    ).scalars().all()
    hc_rows = (
        await session.execute(
            select(HolidayCalendar.holiday_name, HolidayCalendar.branch).where(
                HolidayCalendar.company_id == ctx.company_id,
                HolidayCalendar.holiday_date == eval_date,
            )
        )
    ).all()

    company_holiday_name: Optional[str] = str(h_rows[0]) if h_rows else None
    branch_holidays: dict[str, str] = {}
    for h_name, h_branch in hc_rows:
        if not h_branch or not str(h_branch).strip():
            company_holiday_name = company_holiday_name or str(h_name)
        else:
            branch_holidays[str(h_branch).strip().lower()] = str(h_name)

    # 2. Published approved ShiftPlanEntry
    roster_rows = (
        await session.execute(
            select(ShiftPlanEntry)
            .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
            .where(
                ShiftPlanEntry.company_id == ctx.company_id,
                ShiftPlanEntry.shift_date == eval_date,
                ShiftPlanEntry.employee_id.in_(emp_ids),
                ShiftPlan.status == ShiftPlanStatus.PUBLISHED,
                ShiftPlanEntry.approval_status == EntryApprovalStatus.APPROVED,
            )
        )
    ).scalars().all()
    roster_by_emp = {entry.employee_id: entry for entry in roster_rows}

    # 3. Effective Shift Assignments + Shifts + CompanySettings
    assign_rows = (
        await session.execute(
            select(EmployeeShiftAssignment)
            .where(
                EmployeeShiftAssignment.company_id == ctx.company_id,
                EmployeeShiftAssignment.employee_id.in_(emp_ids),
                EmployeeShiftAssignment.effective_from <= eval_date,
                or_(
                    EmployeeShiftAssignment.effective_to.is_(None),
                    EmployeeShiftAssignment.effective_to >= eval_date,
                ),
            )
            .order_by(EmployeeShiftAssignment.effective_from.desc())
        )
    ).scalars().all()
    assign_by_emp: dict[uuid.UUID, EmployeeShiftAssignment] = {}
    for a in assign_rows:
        assign_by_emp.setdefault(a.employee_id, a)

    shift_rows = (
        await session.execute(
            select(Shift).where(
                Shift.company_id == ctx.company_id,
                Shift.deleted_at.is_(None),
                Shift.is_active == True,  # noqa: E712
            )
        )
    ).scalars().all()
    shifts_by_id = {s.id: s for s in shift_rows}
    shifts_by_name = {s.name.strip().lower(): s for s in shift_rows if s.name}
    default_shift = next((s for s in shift_rows if s.is_default), None)

    cs_working_days_raw = (
        await session.execute(
            select(CompanySettings.working_days).where(CompanySettings.company_id == ctx.company_id)
        )
    ).scalar_one_or_none()
    company_working_days = _normalize_working_days(cs_working_days_raw)

    # 4. Approved LeaveRequest overlapping eval_date
    leave_rows = (
        await session.execute(
            select(LeaveRequest.employee_id, LeaveRequest.leave_type)
            .where(
                LeaveRequest.employee_id.in_(emp_ids),
                func.upper(LeaveRequest.status) == "APPROVED",
                LeaveRequest.start_date <= eval_date,
                LeaveRequest.end_date >= eval_date,
            )
        )
    ).all()
    leave_by_emp = {emp_id: leave_type for emp_id, leave_type in leave_rows}

    # 5. Attendance logs matching eval_date (or local date of check_in_time in company timezone)
    att_rows = (
        await session.execute(
            select(Attendance)
            .where(
                Attendance.employee_id.in_(emp_ids),
                or_(Attendance.company_id == ctx.company_id, Attendance.company_id.is_(None)),
                Attendance.date >= eval_date - timedelta(days=1),
                Attendance.date <= eval_date + timedelta(days=1),
            )
        )
    ).scalars().all()
    att_by_emp: dict[uuid.UUID, Attendance] = {}
    for att in att_rows:
        local_checkin_date = (
            to_company_local(att.check_in_time, tz).date() if att.check_in_time is not None else None
        )
        if att.date == eval_date:
            att_by_emp[att.employee_id] = att
        elif local_checkin_date == eval_date and att.employee_id not in att_by_emp:
            att_by_emp[att.employee_id] = att

    weekday_abbr = eval_date.strftime("%a")
    present_cnt = 0
    late_cnt = 0
    wfh_cnt = 0
    missing_co_cnt = 0
    on_leave_cnt = 0
    holiday_off_cnt = 0
    absent_cnt = 0
    records: list[dict[str, Any]] = []

    for emp in employees:
        att = att_by_emp.get(emp.id)
        roster = roster_by_emp.get(emp.id)
        branch_key = (emp.branch or "").strip().lower()
        emp_holiday = company_holiday_name or (branch_holidays.get(branch_key) if branch_key else None)

        # Resolve shift for working-days check & display
        emp_shift: Optional[Shift] = None
        if roster and roster.shift_id and roster.shift_id in shifts_by_id:
            emp_shift = shifts_by_id[roster.shift_id]
        elif emp.id in assign_by_emp and assign_by_emp[emp.id].shift_id in shifts_by_id:
            emp_shift = shifts_by_id[assign_by_emp[emp.id].shift_id]
        elif emp.shift_id and emp.shift_id in shifts_by_id:
            emp_shift = shifts_by_id[emp.shift_id]
        elif emp.shift and emp.shift.strip().lower() in shifts_by_name:
            emp_shift = shifts_by_name[emp.shift.strip().lower()]
        else:
            emp_shift = default_shift

        shift_name = (att.shift_name if att and att.shift_name else None) or (
            emp_shift.name if emp_shift else (emp.shift or "Default")
        )
        working_days = _normalize_working_days(emp_shift.working_days) if emp_shift else company_working_days

        att_status_lower = str(att.status or "").strip().lower() if att else ""
        if att is not None and att_status_lower != "absent":
            is_late = bool(att.is_late) or att_status_lower == "late"
            is_wfh = att_status_lower in {"wfh", "remote"} or str(att.punch_verified_by or "").strip().lower() == "remote"
            missing_co = att.check_in_time is not None and att.check_out_time is None
            present_cnt += 1
            if is_late:
                late_cnt += 1
            if is_wfh:
                wfh_cnt += 1
            if missing_co:
                missing_co_cnt += 1
            records.append({
                "id": str(emp.id),
                "employee_id": emp.employee_id,
                "name": emp_full_name(emp),
                "department": emp.department,
                "designation": emp.designation,
                "classification": "present",
                "status": att.status,
                "is_late": is_late,
                "late_minutes": int(att.late_minutes or 0),
                "is_wfh": is_wfh,
                "missing_checkout": missing_co,
                "check_in_local": format_local_time(att.check_in_time, tz),
                "check_out_local": format_local_time(att.check_out_time, tz),
                "shift_name": shift_name,
                "working_hours": round(float(att.working_hours), 2) if att.working_hours is not None else None,
            })
            continue

        # Not checked in: evaluate holiday -> weekly/roster off -> approved leave -> absent
        if emp_holiday or (roster and roster.shift_type == ShiftType.HOLIDAY):
            holiday_off_cnt += 1
            records.append({
                "id": str(emp.id),
                "employee_id": emp.employee_id,
                "name": emp_full_name(emp),
                "department": emp.department,
                "designation": emp.designation,
                "classification": "holiday_or_off",
                "off_reason": f"Holiday ({emp_holiday})" if emp_holiday else "Holiday",
                "shift_name": shift_name,
            })
            continue

        is_roster_off = bool(roster and roster.shift_type in {ShiftType.OFF, ShiftType.WEEKLY_OFF})
        is_roster_work = bool(roster and roster.shift_type not in {ShiftType.OFF, ShiftType.WEEKLY_OFF, ShiftType.HOLIDAY, ShiftType.LEAVE})
        is_weekly_off = (not is_roster_work) and (weekday_abbr not in working_days)
        if is_roster_off or is_weekly_off:
            holiday_off_cnt += 1
            records.append({
                "id": str(emp.id),
                "employee_id": emp.employee_id,
                "name": emp_full_name(emp),
                "department": emp.department,
                "designation": emp.designation,
                "classification": "holiday_or_off",
                "off_reason": "Roster Off" if is_roster_off else "Weekly Off",
                "shift_name": shift_name,
            })
            continue

        if emp.id in leave_by_emp or (roster and roster.shift_type == ShiftType.LEAVE):
            on_leave_cnt += 1
            records.append({
                "id": str(emp.id),
                "employee_id": emp.employee_id,
                "name": emp_full_name(emp),
                "department": emp.department,
                "designation": emp.designation,
                "classification": "on_leave",
                "leave_type": leave_by_emp.get(emp.id, "Approved Leave"),
                "shift_name": shift_name,
            })
            continue

        absent_cnt += 1
        records.append({
            "id": str(emp.id),
            "employee_id": emp.employee_id,
            "name": emp_full_name(emp),
            "department": emp.department,
            "designation": emp.designation,
            "classification": "absent",
            "status": "Absent",
            "shift_name": shift_name,
        })

    total_scheduled = present_cnt + on_leave_cnt + absent_cnt
    return {
        "date": eval_date.isoformat(),
        "timezone": tz_name,
        "total_active": len(employees),
        "total_scheduled": total_scheduled,
        "present": present_cnt,
        "late": late_cnt,
        "absent": absent_cnt,
        "on_leave": on_leave_cnt,
        "wfh": wfh_cnt,
        "holiday_or_off": holiday_off_cnt,
        "missing_checkout": missing_co_cnt,
        "holiday_name": company_holiday_name,
        "records": records,
    }


# ---------------------------------------------------------------------------
# 12. attendance.daily_summary
# ---------------------------------------------------------------------------


async def attendance_daily_summary(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[AttendanceDailySummaryInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """Summarize daily attendance accounting for holidays, weekly offs, shifts, and approved leaves."""
    module = "attendance"
    tool_name = "attendance.daily_summary"
    p = validate_params(params, AttendanceDailySummaryInput)

    scope, visible_ids = resolve_hr_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    eval_res = await evaluate_daily_attendance(
        session,
        ctx,
        target_date=p.target_date,
        department=p.department,
        scope=scope,
        visible_ids=visible_ids,
    )
    if eval_res["total_active"] == 0:
        return empty_output(
            ctx,
            module,
            tool_name,
            f"No active employees found in scope for {eval_res['date']}.",
            data={k: v for k, v in eval_res.items() if k != "records"},
        )

    attendance_rate = (
        round((eval_res["present"] / eval_res["total_scheduled"]) * 100.0, 2)
        if eval_res["total_scheduled"] > 0
        else 0.0
    )
    summary_data = {
        "date": eval_res["date"],
        "timezone": eval_res["timezone"],
        "scope": scope,
        "total_active": eval_res["total_active"],
        "total_scheduled": eval_res["total_scheduled"],
        "present": eval_res["present"],
        "late": eval_res["late"],
        "absent": eval_res["absent"],
        "on_leave": eval_res["on_leave"],
        "wfh": eval_res["wfh"],
        "holiday_or_off": eval_res["holiday_or_off"],
        "missing_checkout": eval_res["missing_checkout"],
        "attendance_rate_pct": attendance_rate,
        "holiday_name": eval_res["holiday_name"],
    }

    table_rows = [
        ["Scheduled Employees", eval_res["total_scheduled"]],
        ["Present", eval_res["present"]],
        ["Late Arrivals", eval_res["late"]],
        ["Work From Home (WFH)", eval_res["wfh"]],
        ["Absent", eval_res["absent"]],
        ["On Approved Leave", eval_res["on_leave"]],
        ["Holiday / Weekly Off", eval_res["holiday_or_off"]],
        ["Missing Checkout", eval_res["missing_checkout"]],
        ["Attendance Rate", f"{attendance_rate:.2f}%"],
    ]
    chart_data = [
        {"status": "Present", "count": eval_res["present"]},
        {"status": "Late", "count": eval_res["late"]},
        {"status": "WFH", "count": eval_res["wfh"]},
        {"status": "On Leave", "count": eval_res["on_leave"]},
        {"status": "Absent", "count": eval_res["absent"]},
        {"status": "Holiday/Off", "count": eval_res["holiday_or_off"]},
    ]

    return ok_output(
        ctx,
        module,
        tool_name,
        (
            f"Attendance summary for {eval_res['date']} ({eval_res['timezone']}): "
            f"{eval_res['present']}/{eval_res['total_scheduled']} scheduled present "
            f"({eval_res['late']} late, {eval_res['on_leave']} on leave, "
            f"{eval_res['absent']} absent, {eval_res['holiday_or_off']} holiday/off)."
        ),
        data=summary_data,
        tables=[ToolTable(title=f"Attendance Summary ({eval_res['date']})", headers=["Metric", "Count"], rows=table_rows)],
        charts=[ToolChart(title=f"Daily Attendance Breakdown ({eval_res['date']})", chart_type="bar", data=chart_data)],
        result_count=eval_res["total_active"],
    )


# ---------------------------------------------------------------------------
# 13. attendance.list_absent
# ---------------------------------------------------------------------------


async def attendance_list_absent(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[AttendanceListAbsentInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List scheduled employees absent on target date (excluding approved leave, holidays & weekly offs)."""
    module = "attendance"
    tool_name = "attendance.list_absent"
    p = validate_params(params, AttendanceListAbsentInput)

    scope, visible_ids = resolve_hr_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    eval_res = await evaluate_daily_attendance(
        session,
        ctx,
        target_date=p.target_date,
        department=p.department,
        scope=scope,
        visible_ids=visible_ids,
    )
    absent_records = [r for r in eval_res["records"] if r["classification"] == "absent"]
    total = len(absent_records)
    pagination = build_pagination(p.page, p.limit, total)

    note = (
        f"{eval_res['on_leave']} employee(s) on approved leave and "
        f"{eval_res['holiday_or_off']} on holiday/weekly off are excluded."
    )
    if total == 0:
        return empty_output(
            ctx,
            module,
            tool_name,
            f"No unscheduled absences for {eval_res['date']} ({note}).",
            data={
                "date": eval_res["date"],
                "timezone": eval_res["timezone"],
                "total_scheduled": eval_res["total_scheduled"],
                "on_leave_count": eval_res["on_leave"],
                "holiday_or_off_count": eval_res["holiday_or_off"],
                "absent_employees": [],
            },
            pagination=pagination,
        )

    start = (p.page - 1) * p.limit
    page_items = absent_records[start : start + p.limit]
    table_rows = [
        [r["employee_id"], r["name"], r["department"], r["designation"], r["shift_name"], "Absent"]
        for r in page_items
    ]

    return ok_output(
        ctx,
        module,
        tool_name,
        f"{total} scheduled employee(s) absent on {eval_res['date']}. {note}",
        data={
            "date": eval_res["date"],
            "timezone": eval_res["timezone"],
            "total_scheduled": eval_res["total_scheduled"],
            "on_leave_count": eval_res["on_leave"],
            "holiday_or_off_count": eval_res["holiday_or_off"],
            "absent_employees": page_items,
        },
        tables=[
            ToolTable(
                title=f"Absent Employees ({eval_res['date']})",
                headers=["Employee ID", "Employee Name", "Department", "Designation", "Shift", "Status"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(page_items),
    )


# ---------------------------------------------------------------------------
# 14. attendance.list_late
# ---------------------------------------------------------------------------


async def attendance_list_late(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[AttendanceListLateInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List employees who checked in late and/or have missing check-outs on target date."""
    module = "attendance"
    tool_name = "attendance.list_late"
    p = validate_params(params, AttendanceListLateInput)

    scope, visible_ids = resolve_hr_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    eval_res = await evaluate_daily_attendance(
        session,
        ctx,
        target_date=p.target_date,
        department=p.department,
        scope=scope,
        visible_ids=visible_ids,
    )
    present_records = [r for r in eval_res["records"] if r["classification"] == "present"]
    if p.mode == "late":
        matched = [r for r in present_records if r.get("is_late")]
    elif p.mode == "missing_checkout":
        matched = [r for r in present_records if r.get("missing_checkout")]
    else:
        matched = [r for r in present_records if r.get("is_late") or r.get("missing_checkout")]

    matched.sort(key=lambda r: (-(r.get("late_minutes") or 0), r["name"]))
    total = len(matched)
    pagination = build_pagination(p.page, p.limit, total)

    if total == 0:
        return empty_output(
            ctx,
            module,
            tool_name,
            f"No {p.mode.replace('_', ' ')} records found for {eval_res['date']}.",
            data={"date": eval_res["date"], "timezone": eval_res["timezone"], "mode": p.mode},
            pagination=pagination,
        )

    start = (p.page - 1) * p.limit
    page_items = matched[start : start + p.limit]
    table_rows = [
        [
            r["employee_id"],
            r["name"],
            r["department"],
            r.get("check_in_local") or "N/A",
            r.get("check_out_local") or ("Missing" if r.get("missing_checkout") else "N/A"),
            r.get("late_minutes") or 0,
            r.get("shift_name") or "Default",
            "Late & Missing Checkout"
            if (r.get("is_late") and r.get("missing_checkout"))
            else ("Late" if r.get("is_late") else "Missing Checkout"),
        ]
        for r in page_items
    ]

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} attendance exception(s) ({p.mode}) on {eval_res['date']} ({eval_res['timezone']}).",
        data={
            "date": eval_res["date"],
            "timezone": eval_res["timezone"],
            "mode": p.mode,
            "late_count": eval_res["late"],
            "missing_checkout_count": eval_res["missing_checkout"],
            "items": page_items,
        },
        tables=[
            ToolTable(
                title=f"Late / Missing Checkout ({eval_res['date']})",
                headers=[
                    "Employee ID",
                    "Employee Name",
                    "Department",
                    "Check-In",
                    "Check-Out",
                    "Late (mins)",
                    "Shift",
                    "Flag",
                ],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(page_items),
    )


# ---------------------------------------------------------------------------
# 15. attendance.employee_history
# ---------------------------------------------------------------------------


async def attendance_employee_history(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[AttendanceEmployeeHistoryInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """Query employee attendance history over a date range OR department-wise attendance comparison."""
    module = "attendance"
    tool_name = "attendance.employee_history"
    p = validate_params(params, AttendanceEmployeeHistoryInput)

    scope, visible_ids = resolve_hr_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    tz = resolve_tz(ctx)
    today = company_today(ctx)
    end_d = p.end_date or today
    start_d = p.start_date or (end_d - timedelta(days=6))
    if start_d > end_d:
        start_d, end_d = end_d, start_d

    # Department comparison mode
    if p.group_by == "department":
        if scope == "self":
            return denied_output(
                ctx, module, tool_name, "Access denied: Department attendance comparisons require manager or HR access."
            )
        emp_filters: list[Any] = [
            Employee.company_id == ctx.company_id,
            Employee.is_deleted == False,  # noqa: E712
            func.upper(Employee.status) == "ACTIVE",
        ]
        if scope == "team":
            if not visible_ids:
                return empty_output(ctx, module, tool_name, "No employees found in your team.")
            emp_filters.append(Employee.id.in_(list(visible_ids)))
        if p.department and p.department.strip().lower() not in {"", "all"}:
            emp_filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())

        headcount_rows = (
            await session.execute(
                select(Employee.department, func.count(Employee.id))
                .where(and_(*emp_filters))
                .group_by(Employee.department)
            )
        ).all()
        dept_headcount = {str(d or "Unassigned"): int(c or 0) for d, c in headcount_rows}
        if not dept_headcount:
            return empty_output(ctx, module, tool_name, "No active employees found for department comparison.")

        att_rows = (
            await session.execute(
                select(
                    Employee.department,
                    func.count(Attendance.id).label("total_logs"),
                    func.coalesce(
                        func.sum(case((func.lower(Attendance.status) != "absent", 1), else_=0)), 0
                    ).label("present_logs"),
                    func.coalesce(
                        func.sum(
                            case(
                                (or_(Attendance.is_late.is_(True), func.lower(Attendance.status) == "late"), 1),
                                else_=0,
                            )
                        ),
                        0,
                    ).label("late_logs"),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    or_(
                                        func.lower(Attendance.status).in_(("wfh", "remote")),
                                        func.lower(Attendance.punch_verified_by) == "remote",
                                    ),
                                    1,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ).label("wfh_logs"),
                )
                .select_from(Attendance)
                .join(Employee, Attendance.employee_id == Employee.id)
                .where(
                    and_(
                        *emp_filters,
                        Attendance.date >= start_d,
                        Attendance.date <= end_d,
                        or_(Attendance.company_id == ctx.company_id, Attendance.company_id.is_(None)),
                    )
                )
                .group_by(Employee.department)
            )
        ).all()
        att_by_dept = {
            str(d or "Unassigned"): {
                "present_logs": int(pres or 0),
                "late_logs": int(late or 0),
                "wfh_logs": int(wfh or 0),
            }
            for d, _, pres, late, wfh in att_rows
        }

        # Approximate working weekdays in [start_d, end_d] for rate denominator
        workdays = sum(
            1 for idx in range((end_d - start_d).days + 1) if (start_d + timedelta(days=idx)).weekday() < 5
        )
        workdays = max(1, workdays)

        comp_items: list[dict[str, Any]] = []
        table_rows: list[list[Any]] = []
        chart_data: list[dict[str, Any]] = []
        for dept_name, hc in sorted(dept_headcount.items(), key=lambda x: -x[1]):
            stats = att_by_dept.get(dept_name, {"present_logs": 0, "late_logs": 0, "wfh_logs": 0})
            denom = max(1, hc * workdays)
            rate = min(100.0, round((stats["present_logs"] / denom) * 100.0, 2))
            comp_items.append({
                "department": dept_name,
                "active_employees": hc,
                "present_check_ins": stats["present_logs"],
                "late_arrivals": stats["late_logs"],
                "wfh_check_ins": stats["wfh_logs"],
                "attendance_rate_pct": rate,
            })
            table_rows.append([
                dept_name,
                hc,
                stats["present_logs"],
                stats["late_logs"],
                stats["wfh_logs"],
                f"{rate:.2f}%",
            ])
            chart_data.append({"department": dept_name, "attendance_rate": rate, "check_ins": stats["present_logs"]})

        return ok_output(
            ctx,
            module,
            tool_name,
            f"Department attendance comparison from {start_d.isoformat()} to {end_d.isoformat()} ({len(comp_items)} departments).",
            data={"start_date": start_d.isoformat(), "end_date": end_d.isoformat(), "departments": comp_items},
            tables=[
                ToolTable(
                    title=f"Department Attendance ({start_d.isoformat()} to {end_d.isoformat()})",
                    headers=["Department", "Active Employees", "Check-Ins", "Late", "WFH", "Attendance Rate (%)"],
                    rows=table_rows,
                )
            ],
            charts=[ToolChart(title="Department Attendance Rate (%)", chart_type="bar", data=chart_data)],
            result_count=len(comp_items),
        )

    # Individual / scoped daily attendance history
    emp_filters = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
    ]
    target_emp: Optional[Employee] = None
    if p.employee_id or p.employee_name or p.mine or scope == "self":
        target_emp, err_out = await resolve_target_employee(
            session,
            ctx,
            module=module,
            tool_name=tool_name,
            employee_id=p.employee_id,
            employee_name=p.employee_name,
            mine=p.mine or (scope == "self" and not p.employee_id and not p.employee_name),
            scope_mode="hr",
        )
        if err_out is not None:
            return err_out
        if target_emp:
            emp_filters.append(Employee.id == target_emp.id)
    elif scope == "team":
        if not visible_ids:
            return empty_output(ctx, module, tool_name, "No employees found in your team.")
        emp_filters.append(Employee.id.in_(list(visible_ids)))

    if p.department and p.department.strip().lower() not in {"", "all"}:
        emp_filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())

    att_conds = [
        *emp_filters,
        or_(Attendance.company_id == ctx.company_id, Attendance.company_id.is_(None)),
        Attendance.date >= start_d,
        Attendance.date <= end_d,
    ]
    total = int(
        (
            await session.execute(
                select(func.count(Attendance.id))
                .select_from(Attendance)
                .join(Employee, Attendance.employee_id == Employee.id)
                .where(and_(*att_conds))
            )
        ).scalar()
        or 0
    )
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(
            ctx,
            module,
            tool_name,
            f"No attendance logs found between {start_d.isoformat()} and {end_d.isoformat()}.",
            pagination=pagination,
        )

    offset = (p.page - 1) * p.limit
    rows = (
        await session.execute(
            select(
                Attendance,
                Employee.employee_id,
                Employee.first_name,
                Employee.last_name,
                Employee.department,
            )
            .join(Employee, Attendance.employee_id == Employee.id)
            .where(and_(*att_conds))
            .order_by(Attendance.date.desc(), Attendance.check_in_time.desc())
            .limit(p.limit)
            .offset(offset)
        )
    ).all()

    history_items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for att, emp_code, f_name, l_name, dept in rows:
        name = f"{f_name or ''} {l_name or ''}".strip()
        cin = format_local_time(att.check_in_time, tz)
        cout = format_local_time(att.check_out_time, tz)
        hrs = round(float(att.working_hours), 2) if att.working_hours is not None else None
        history_items.append({
            "date": att.date.isoformat(),
            "employee_id": emp_code,
            "employee_name": name,
            "department": dept,
            "status": att.status,
            "check_in": cin,
            "check_out": cout,
            "working_hours": hrs,
            "is_late": bool(att.is_late),
            "late_minutes": int(att.late_minutes or 0),
            "overtime_hours": round(float(att.overtime_hours or 0.0), 2),
        })
        table_rows.append([
            att.date.isoformat(),
            emp_code,
            name,
            dept,
            att.status,
            cin or "N/A",
            cout or "Missing",
            f"{hrs:.2f}" if hrs is not None else "-",
            int(att.late_minutes or 0),
        ])

    subject_label = emp_full_name(target_emp) if target_emp else f"{scope} scope"
    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} attendance record(s) for {subject_label} ({start_d.isoformat()} to {end_d.isoformat()}).",
        data={
            "start_date": start_d.isoformat(),
            "end_date": end_d.isoformat(),
            "timezone": str(getattr(ctx, "company_timezone", None) or tz.key),
            "records": history_items,
            "total": total,
        },
        tables=[
            ToolTable(
                title="Attendance History",
                headers=["Date", "Employee ID", "Employee Name", "Department", "Status", "Check-In", "Check-Out", "Hours", "Late (mins)"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(history_items),
    )


# ---------------------------------------------------------------------------
# 16. leave.list_pending
# ---------------------------------------------------------------------------


async def leave_list_pending(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[LeaveListPendingInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List pending leave requests in caller's authorized scope."""
    module = "leave"
    tool_name = "leave.list_pending"
    p = validate_params(params, LeaveListPendingInput)

    scope, visible_ids = resolve_hr_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    filters: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
        func.upper(LeaveRequest.status) == "PENDING",
    ]
    if scope in ("team", "self"):
        id_list = list(visible_ids or frozenset())
        if not id_list:
            return empty_output(ctx, module, tool_name, "No employees found in your authorized leave scope.")
        filters.append(LeaveRequest.employee_id.in_(id_list))
    if p.department and p.department.strip().lower() not in {"", "all"}:
        filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())
    if p.leave_type and p.leave_type.strip().lower() not in {"", "all"}:
        filters.append(func.lower(LeaveRequest.leave_type).ilike(f"%{p.leave_type.strip().lower()}%"))
    if p.employee_id:
        uid = parse_uuid(p.employee_id)
        if uid is not None:
            filters.append(Employee.id == uid)
        else:
            filters.append(func.upper(Employee.employee_id) == p.employee_id.strip().upper())

    total = int(
        (
            await session.execute(
                select(func.count(LeaveRequest.id))
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(and_(*filters))
            )
        ).scalar()
        or 0
    )
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(ctx, module, tool_name, "No pending leave requests found.", pagination=pagination)

    offset = (p.page - 1) * p.limit
    rows = (
        await session.execute(
            select(
                LeaveRequest,
                Employee.employee_id,
                Employee.first_name,
                Employee.last_name,
                Employee.department,
            )
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .where(and_(*filters))
            .order_by(LeaveRequest.start_date.asc(), LeaveRequest.created_at.desc())
            .limit(p.limit)
            .offset(offset)
        )
    ).all()

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for req, emp_code, f_name, l_name, dept in rows:
        name = f"{f_name or ''} {l_name or ''}".strip()
        items.append({
            "id": str(req.id),
            "employee_id": emp_code,
            "employee_name": name,
            "department": dept,
            "leave_type": req.leave_type,
            "start_date": req.start_date.isoformat(),
            "end_date": req.end_date.isoformat(),
            "total_days": float(req.total_days),
            "status": req.status,
            "applied_at": req.created_at.date().isoformat() if req.created_at else None,
        })
        table_rows.append([
            emp_code,
            name,
            dept,
            req.leave_type,
            req.start_date.isoformat(),
            req.end_date.isoformat(),
            float(req.total_days),
            req.status,
        ])

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} pending leave request(s) (showing {len(items)} on page {p.page}).",
        data={"pending_leaves": items, "total": total, "scope": scope},
        tables=[
            ToolTable(
                title="Pending Leave Requests",
                headers=["Employee ID", "Employee Name", "Department", "Leave Type", "Start Date", "End Date", "Days", "Status"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 17. leave.list_current
# ---------------------------------------------------------------------------


async def leave_list_current(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[LeaveListCurrentInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List approved/filtered leave requests overlapping a date range with optional department summary."""
    module = "leave"
    tool_name = "leave.list_current"
    p = validate_params(params, LeaveListCurrentInput)

    scope, visible_ids = resolve_hr_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    today = company_today(ctx)
    start_d = p.start_date or today
    end_d = p.end_date or start_d
    if start_d > end_d:
        start_d, end_d = end_d, start_d

    filters: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
        LeaveRequest.start_date <= end_d,
        LeaveRequest.end_date >= start_d,
    ]
    if scope in ("team", "self"):
        id_list = list(visible_ids or frozenset())
        if not id_list:
            return empty_output(ctx, module, tool_name, "No employees found in your authorized leave scope.")
        filters.append(LeaveRequest.employee_id.in_(id_list))
    if p.status and p.status.strip().lower() not in {"", "all"}:
        filters.append(func.upper(LeaveRequest.status) == p.status.strip().upper())
    if p.department and p.department.strip().lower() not in {"", "all"}:
        filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())

    total = int(
        (
            await session.execute(
                select(func.count(LeaveRequest.id))
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(and_(*filters))
            )
        ).scalar()
        or 0
    )
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(
            ctx,
            module,
            tool_name,
            f"No leave records found between {start_d.isoformat()} and {end_d.isoformat()}.",
            pagination=pagination,
        )

    offset = (p.page - 1) * p.limit
    rows = (
        await session.execute(
            select(
                LeaveRequest,
                Employee.employee_id,
                Employee.first_name,
                Employee.last_name,
                Employee.department,
            )
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .where(and_(*filters))
            .order_by(LeaveRequest.start_date.asc(), Employee.first_name.asc())
            .limit(p.limit)
            .offset(offset)
        )
    ).all()

    dept_summary: list[dict[str, Any]] = []
    if p.include_department_summary and scope != "self":
        dept_rows = (
            await session.execute(
                select(
                    Employee.department,
                    func.count(func.distinct(LeaveRequest.employee_id)),
                    func.coalesce(func.sum(LeaveRequest.total_days), 0),
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(and_(*filters))
                .group_by(Employee.department)
                .order_by(func.count(func.distinct(LeaveRequest.employee_id)).desc())
            )
        ).all()
        dept_summary = [
            {
                "department": d or "Unassigned",
                "employees_count": int(emp_cnt or 0),
                "total_days": float(days or 0),
            }
            for d, emp_cnt, days in dept_rows
        ]

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for req, emp_code, f_name, l_name, dept in rows:
        name = f"{f_name or ''} {l_name or ''}".strip()
        items.append({
            "id": str(req.id),
            "employee_id": emp_code,
            "employee_name": name,
            "department": dept,
            "leave_type": req.leave_type,
            "start_date": req.start_date.isoformat(),
            "end_date": req.end_date.isoformat(),
            "total_days": float(req.total_days),
            "status": req.status,
        })
        table_rows.append([
            emp_code,
            name,
            dept,
            req.leave_type,
            req.start_date.isoformat(),
            req.end_date.isoformat(),
            float(req.total_days),
            req.status,
        ])

    charts = (
        [ToolChart(title="Leaves by Department", chart_type="bar", data=dept_summary)]
        if dept_summary
        else []
    )
    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} leave record(s) from {start_d.isoformat()} to {end_d.isoformat()}.",
        data={
            "start_date": start_d.isoformat(),
            "end_date": end_d.isoformat(),
            "leaves": items,
            "department_summary": dept_summary,
            "total": total,
        },
        tables=[
            ToolTable(
                title=f"Leaves ({start_d.isoformat()} to {end_d.isoformat()})",
                headers=["Employee ID", "Employee Name", "Department", "Leave Type", "Start Date", "End Date", "Days", "Status"],
                rows=table_rows,
                total=total,
            )
        ],
        charts=charts,
        pagination=pagination,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 18. leave.get_balance
# ---------------------------------------------------------------------------


async def leave_get_balance(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[LeaveGetBalanceInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """Return leave balances, policy allocations, and available comp-off balance for caller or authorized report."""
    module = "leave"
    tool_name = "leave.get_balance"
    p = validate_params(params, LeaveGetBalanceInput)

    target_emp, err_out = await resolve_target_employee(
        session,
        ctx,
        module=module,
        tool_name=tool_name,
        employee_id=p.employee_id,
        employee_name=p.employee_name,
        mine=p.mine,
        scope_mode="hr",
    )
    if err_out is not None or target_emp is None:
        return err_out or empty_output(ctx, module, tool_name, "Employee not found.")

    today = company_today(ctx)
    lb_filters: list[Any] = [
        LeaveBalance.employee_id == target_emp.id,
        LeaveBalance.company_id == ctx.company_id,
    ]
    if p.year is not None:
        lb_filters.append(LeaveBalance.year == p.year)

    lb_rows = list((await session.execute(select(LeaveBalance).where(and_(*lb_filters)))).scalars().all())

    pol_rows = list(
        (
            await session.execute(
                select(EmployeeLeavePolicy).where(
                    EmployeeLeavePolicy.employee_id == target_emp.id,
                    or_(EmployeeLeavePolicy.effective_from.is_(None), EmployeeLeavePolicy.effective_from <= today),
                    or_(EmployeeLeavePolicy.effective_to.is_(None), EmployeeLeavePolicy.effective_to >= today),
                )
            )
        )
        .scalars()
        .all()
    )

    comp_off_rows = list(
        (
            await session.execute(
                select(CompOffLedger).where(
                    CompOffLedger.employee_id == target_emp.id,
                    or_(CompOffLedger.company_id == ctx.company_id, CompOffLedger.company_id.is_(None)),
                    func.upper(CompOffLedger.status).in_(["EARNED", "AVAILABLE"]),
                    or_(CompOffLedger.expiry_date.is_(None), CompOffLedger.expiry_date >= today),
                )
            )
        )
        .scalars()
        .all()
    )

    balances_by_type: dict[str, dict[str, Any]] = {}
    for lb in lb_rows:
        key = lb.leave_type.strip().upper()
        balances_by_type[key] = {
            "leave_type": lb.leave_type,
            "year": lb.year,
            "allocated_days": float(lb.allocated_days or 0),
            "carried_forward_days": float(lb.carried_forward_days or 0),
            "used_days": float(lb.used_days or 0),
            "remaining_days": float(lb.remaining_days),
            "source": "leave_balance_ledger",
        }

    for pol in pol_rows:
        key = pol.leave_type.strip().upper()
        if key not in balances_by_type:
            total_d = float(pol.total_days or 0)
            used_d = float(pol.used_days or 0)
            balances_by_type[key] = {
                "leave_type": pol.leave_type,
                "year": today.year,
                "allocated_days": total_d,
                "carried_forward_days": 0.0,
                "used_days": used_d,
                "remaining_days": max(0.0, round(total_d - used_d, 2)),
                "source": "employee_leave_policy",
            }

    comp_off_days = round(sum(float(c.credit_days or 0) for c in comp_off_rows), 2)
    items = sorted(balances_by_type.values(), key=lambda x: x["leave_type"])

    if not items and comp_off_days <= 0:
        return empty_output(
            ctx,
            module,
            tool_name,
            f"No leave balances or policies configured for {emp_full_name(target_emp)}.",
        )

    table_rows = [
        [
            item["leave_type"],
            item["allocated_days"],
            item["carried_forward_days"],
            item["used_days"],
            item["remaining_days"],
        ]
        for item in items
    ]
    if comp_off_days > 0:
        table_rows.append(["Comp-Off (Available)", comp_off_days, 0.0, 0.0, comp_off_days])

    emp_name = emp_full_name(target_emp)
    return ok_output(
        ctx,
        module,
        tool_name,
        f"Leave balances for {emp_name} ({target_emp.employee_id}): {len(items)} leave type(s), {comp_off_days} comp-off day(s) available.",
        data={
            "employee": {
                "id": str(target_emp.id),
                "employee_id": target_emp.employee_id,
                "name": emp_name,
                "department": target_emp.department,
            },
            "balances": items,
            "comp_off_available_days": comp_off_days,
        },
        tables=[
            ToolTable(
                title=f"Leave Balance: {emp_name}",
                headers=["Leave Type", "Allocated", "Carried Forward", "Used", "Remaining"],
                rows=table_rows,
            )
        ],
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 19. payroll.get_run_status
# ---------------------------------------------------------------------------


def _map_canonical_payroll_status(
    run: Optional[PayrollRun],
    cycle: Optional[PayCycle],
    batches: list[PaymentBatch],
    payslip_status_counts: dict[str, int],
) -> str:
    """Map DB PayrollRun / PayCycle / PaymentBatch / Payslip states to canonical status label."""
    run_status = (run.status or "").strip().upper() if run else ""
    cycle_status = (cycle.status or "").strip().upper() if cycle else ""

    if run is None:
        if not cycle:
            return "Not processed"
        if cycle_status in {"DRAFT", "SCHEDULED"}:
            return "Not processed"
        if cycle_status in {"RUNNING", "PROCESSING"}:
            return "Processing"
        if cycle_status in {"LOCKED", "APPROVED"}:
            return "Approved"
        if cycle_status in {"COMPLETED", "DISBURSED"}:
            return "Salary paid"
        return "Not processed"

    if run_status in {"DRAFT", "VALIDATED", "OPEN", "NOT_STARTED"}:
        return "Not processed"
    if run_status in {"PROCESSING", "RUNNING", "PROCESSED", "PENDING_APPROVAL"}:
        return "Processing"
    if run_status == "FAILED":
        return "Payment failed"

    # Run is APPROVED / LOCKED / FINALIZED / PAID -> inspect batches and payslips
    batch_statuses = {(b.status or "").strip().upper() for b in batches}
    failed_slips = payslip_status_counts.get("FAILED", 0)
    pending_slips = (
        payslip_status_counts.get("PENDING", 0)
        + payslip_status_counts.get("UNPAID", 0)
        + payslip_status_counts.get("HOLD", 0)
        + payslip_status_counts.get("HELD", 0)
    )
    paid_slips = payslip_status_counts.get("PAID", 0)

    if batch_statuses & {"FAILED", "PARTIAL"} or failed_slips > 0:
        return "Payment failed"
    if batch_statuses & {"SUBMITTED", "PROCESSING"}:
        return "Payment initiated"
    if (batch_statuses and batch_statuses <= {"PAID", "RECONCILED"}) or (
        run_status == "PAID" and pending_slips == 0
    ):
        return "Salary paid"
    if (
        batch_statuses & {"DRAFT", "VALIDATING", "VALIDATED", "PENDING_APPROVAL", "APPROVED", "FILE_GENERATED"}
        or pending_slips > 0
    ):
        return "Payment pending"
    if run_status == "PAID":
        return "Salary paid"
    if run_status in {"APPROVED", "LOCKED", "FINALIZED"}:
        return "Approved"
    return "Not processed"


async def payroll_get_run_status(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[PayrollGetRunStatusInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """Return canonical payroll cycle, run, payment batch, and statutory compliance status."""
    module = "payroll"
    tool_name = "payroll.get_run_status"
    p = validate_params(params, PayrollGetRunStatusInput)

    if ctx.is_super_admin or not ctx.company_id or not ctx.can_access_payroll_org():
        return denied_output(
            ctx,
            module,
            tool_name,
            "Access denied: You do not have permission to view organization payroll runs. "
            "You may view your own payslips using payroll.get_own_payslips.",
            data={"alternative_tool": "payroll.get_own_payslips"},
        )

    run_stmt = select(PayrollRun).where(PayrollRun.company_id == ctx.company_id)
    if p.period_month is not None:
        run_stmt = run_stmt.where(PayrollRun.period_month == p.period_month)
    if p.period_year is not None:
        run_stmt = run_stmt.where(PayrollRun.period_year == p.period_year)
    run_stmt = run_stmt.order_by(desc(PayrollRun.period_year), desc(PayrollRun.period_month), desc(PayrollRun.created_at)).limit(1)
    run = (await session.execute(run_stmt)).scalar_one_or_none()

    target_month = p.period_month or (run.period_month if run else None)
    target_year = p.period_year or (run.period_year if run else None)

    cycle_stmt = select(PayCycle).where(PayCycle.company_id == ctx.company_id)
    if target_month is not None:
        cycle_stmt = cycle_stmt.where(PayCycle.period_month == target_month)
    if target_year is not None:
        cycle_stmt = cycle_stmt.where(PayCycle.period_year == target_year)
    cycle = (
        await session.execute(
            cycle_stmt.order_by(desc(PayCycle.period_year), desc(PayCycle.period_month), desc(PayCycle.created_at)).limit(1)
        )
    ).scalar_one_or_none()

    period: Optional[PayrollPeriod] = None
    if run and run.period_id:
        period = (
            await session.execute(
                select(PayrollPeriod).where(PayrollPeriod.id == run.period_id, PayrollPeriod.company_id == ctx.company_id)
            )
        ).scalar_one_or_none()
    elif target_month and target_year:
        period = (
            await session.execute(
                select(PayrollPeriod)
                .where(
                    PayrollPeriod.company_id == ctx.company_id,
                    PayrollPeriod.period_month == target_month,
                    PayrollPeriod.period_year == target_year,
                )
                .limit(1)
            )
        ).scalar_one_or_none()

    if run is None and cycle is None and period is None:
        return empty_output(ctx, module, tool_name, "No payroll runs or cycles found for the specified period.")

    batches: list[PaymentBatch] = []
    payslip_counts: dict[str, int] = {}
    if run:
        batches = list(
            (
                await session.execute(
                    select(PaymentBatch)
                    .where(
                        PaymentBatch.company_id == ctx.company_id,
                        PaymentBatch.run_id == run.id,
                        func.upper(PaymentBatch.status) != "REJECTED",
                    )
                    .order_by(desc(PaymentBatch.created_at))
                )
            )
            .scalars()
            .all()
        )
        slip_rows = (
            await session.execute(
                select(Payslip.payment_status, func.count(Payslip.id))
                .where(
                    Payslip.company_id == ctx.company_id,
                    Payslip.payroll_run_id == run.id,
                )
                .group_by(Payslip.payment_status)
            )
        ).all()
        payslip_counts = {str(st or "PENDING").upper(): int(cnt or 0) for st, cnt in slip_rows}

    ob_filters: list[Any] = [ComplianceObligation.company_id == ctx.company_id]
    if cycle:
        ob_filters.append(ComplianceObligation.pay_cycle_id == cycle.id)
    ob_rows = (
        await session.execute(
            select(ComplianceObligation.status, func.count(ComplianceObligation.id))
            .where(and_(*ob_filters))
            .group_by(ComplianceObligation.status)
        )
    ).all()
    compliance_summary = {str(st or "PENDING").upper(): int(cnt or 0) for st, cnt in ob_rows}

    canonical_status = _map_canonical_payroll_status(run, cycle, batches, payslip_counts)
    period_label = (
        period.name
        if period
        else (
            f"{target_year}-{target_month:02d}"
            if target_month and target_year
            else (f"{cycle.period_year}-{cycle.period_month:02d}" if cycle else "Latest")
        )
    )

    total_employees = run.total_employees if run else (cycle.total_employees if cycle else 0)
    total_gross = float(run.total_gross if run else (cycle.total_gross if cycle else 0) or 0)
    total_deductions = float(run.total_deductions if run else (cycle.total_deductions if cycle else 0) or 0)
    total_net = float(run.total_net if run else (cycle.total_net if cycle else 0) or 0)
    currency = run.currency if run else "INR"

    batch_summaries = [
        {
            "batch_number": b.batch_number,
            "status": b.status,
            "payment_mode": b.payment_mode,
            "total_records": b.total_records,
        }
        for b in batches
    ]

    data_payload: dict[str, Any] = {
        "period": period_label,
        "period_month": target_month,
        "period_year": target_year,
        "canonical_status": canonical_status,
        "payroll_run_status": run.status if run else None,
        "pay_cycle_status": cycle.status if cycle else None,
        "period_status": period.status if period else None,
        "is_locked": bool(run.is_locked) if run else (bool(cycle.is_locked) if cycle else False),
        "total_employees": total_employees,
        "currency": currency,
        "total_gross": round(total_gross, 2),
        "total_deductions": round(total_deductions, 2),
        "total_net": round(total_net, 2),
        "payslip_payment_counts": payslip_counts,
        "payment_batches": batch_summaries,
        "compliance_obligations": compliance_summary,
    }

    table_rows = [
        ["Period", period_label],
        ["Workflow Status", canonical_status],
        ["Payroll Run Status", run.status if run else "None"],
        ["Pay Cycle Status", cycle.status if cycle else "None"],
        ["Employees", total_employees],
        ["Total Gross", f"{currency} {total_gross:,.2f}"],
        ["Total Deductions", f"{currency} {total_deductions:,.2f}"],
        ["Total Net Payable", f"{currency} {total_net:,.2f}"],
        ["Payslips Paid", payslip_counts.get("PAID", 0)],
        ["Payslips Pending/Hold", payslip_counts.get("PENDING", 0) + payslip_counts.get("HOLD", 0) + payslip_counts.get("UNPAID", 0)],
        ["Payslips Failed", payslip_counts.get("FAILED", 0)],
    ]

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Payroll status for {period_label}: {canonical_status} ({total_employees} employees, Net {currency} {total_net:,.2f}).",
        data=data_payload,
        tables=[ToolTable(title=f"Payroll Status ({period_label})", headers=["Metric", "Value"], rows=table_rows)],
        result_count=1,
    )


# ---------------------------------------------------------------------------
# 20. payroll.list_pending_payments
# ---------------------------------------------------------------------------


async def payroll_list_pending_payments(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[PayrollListPendingPaymentsInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List pending/unpaid/held/failed employee salary payments without exposing bank/PAN/token PII."""
    module = "payroll"
    tool_name = "payroll.list_pending_payments"
    p = validate_params(params, PayrollListPendingPaymentsInput)

    if (
        ctx.is_super_admin
        or not ctx.company_id
        or not ctx.can_access_payroll_org()
        or not ctx.can_access_individual_salaries()
    ):
        return denied_output(
            ctx,
            module,
            tool_name,
            "Access denied: Viewing employee pending salary disbursements requires org payroll and individual salary permissions.",
        )

    target_month = p.period_month
    target_year = p.period_year
    if target_month is None or target_year is None:
        latest_run = (
            await session.execute(
                select(PayrollRun.period_month, PayrollRun.period_year)
                .where(PayrollRun.company_id == ctx.company_id)
                .order_by(desc(PayrollRun.period_year), desc(PayrollRun.period_month), desc(PayrollRun.created_at))
                .limit(1)
            )
        ).one_or_none()
        if latest_run:
            target_month = target_month or latest_run[0]
            target_year = target_year or latest_run[1]

    filters: list[Any] = [
        Payslip.company_id == ctx.company_id,
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
    ]
    if target_month is not None:
        filters.append(Payslip.period_month == target_month)
    if target_year is not None:
        filters.append(Payslip.period_year == target_year)
    if p.department and p.department.strip().lower() not in {"", "all"}:
        filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())

    if p.payment_status and p.payment_status.strip().lower() not in {"", "all"}:
        st = p.payment_status.strip().upper()
        if st in {"PENDING", "UNPAID"}:
            filters.append(func.upper(Payslip.payment_status).in_(["PENDING", "UNPAID"]))
        elif st in {"HOLD", "HELD"}:
            filters.append(func.upper(Payslip.payment_status).in_(["HOLD", "HELD"]))
        else:
            filters.append(func.upper(Payslip.payment_status) == st)
    else:
        filters.append(
            func.upper(Payslip.payment_status).in_(["PENDING", "UNPAID", "HELD", "HOLD", "PROCESSING", "FAILED"])
        )

    total = int(
        (
            await session.execute(
                select(func.count(Payslip.id))
                .select_from(Payslip)
                .join(Employee, Payslip.employee_id == Employee.id)
                .where(and_(*filters))
            )
        ).scalar()
        or 0
    )
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(ctx, module, tool_name, "No matching salary payment records found.", pagination=pagination)

    offset = (p.page - 1) * p.limit
    rows = (
        await session.execute(
            select(
                Payslip.id,
                Payslip.payroll_run_id,
                Payslip.employee_id,
                Payslip.period_month,
                Payslip.period_year,
                Payslip.payment_status,
                Payslip.net_pay,
                Payslip.currency,
                PayrollRun.status.label("run_status"),
                Employee.employee_id.label("emp_code"),
                Employee.first_name,
                Employee.last_name,
                Employee.department,
            )
            .select_from(Payslip)
            .join(Employee, Payslip.employee_id == Employee.id)
            .join(PayrollRun, Payslip.payroll_run_id == PayrollRun.id)
            .where(and_(*filters))
            .order_by(Employee.first_name.asc(), Employee.last_name.asc(), Payslip.id.asc())
            .limit(p.limit)
            .offset(offset)
        )
    ).all()

    # Optional enrichment from PaymentBatchItem (status only — NEVER load bank account/IFSC!)
    run_ids = {r.payroll_run_id for r in rows}
    emp_ids = {r.employee_id for r in rows}
    batch_item_map: dict[tuple[uuid.UUID, uuid.UUID], str] = {}
    if run_ids and emp_ids:
        bi_rows = (
            await session.execute(
                select(
                    PaymentBatch.run_id,
                    PaymentBatchItem.employee_id,
                    PaymentBatchItem.status,
                )
                .select_from(PaymentBatchItem)
                .join(PaymentBatch, PaymentBatchItem.batch_id == PaymentBatch.id)
                .where(
                    PaymentBatch.company_id == ctx.company_id,
                    PaymentBatch.run_id.in_(list(run_ids)),
                    func.upper(PaymentBatch.status) != "REJECTED",
                    PaymentBatchItem.employee_id.in_(list(emp_ids)),
                    func.upper(PaymentBatchItem.status) != "RETRIED",
                )
                .order_by(desc(PaymentBatchItem.created_at))
            )
        ).all()
        for r_id, e_id, bi_status in bi_rows:
            batch_item_map.setdefault((r_id, e_id), bi_status)

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for r in rows:
        name = f"{r.first_name or ''} {r.last_name or ''}".strip()
        period_str = f"{r.period_year}-{r.period_month:02d}"
        disb_status = batch_item_map.get((r.payroll_run_id, r.employee_id)) or r.payment_status
        net_val = round(float(r.net_pay or 0), 2)
        items.append({
            "employee_id": r.emp_code,
            "employee_name": name,
            "department": r.department,
            "period": period_str,
            "payroll_status": r.run_status,
            "payment_status": disb_status,
            "net_pay": net_val,
            "currency": r.currency,
        })
        table_rows.append([
            r.emp_code,
            name,
            r.department,
            period_str,
            r.run_status,
            disb_status,
            f"{r.currency} {net_val:,.2f}",
        ])

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} employee salary payment record(s) (showing {len(items)} on page {p.page}).",
        data={"payments": items, "total": total},
        tables=[
            ToolTable(
                title="Pending / Filtered Salary Payments",
                headers=["Employee ID", "Employee Name", "Department", "Period", "Payroll Status", "Payment Status", "Net Pay"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 21. payroll.get_own_payslips
# ---------------------------------------------------------------------------


async def payroll_get_own_payslips(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[PayrollGetOwnPayslipsInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """Return the authenticated caller's own payslips (never another employee's and never raw tokens/paths)."""
    module = "payroll"
    tool_name = "payroll.get_own_payslips"
    p = validate_params(params, PayrollGetOwnPayslipsInput)

    if ctx.is_super_admin or not ctx.company_id or not ctx.employee_id:
        return denied_output(
            ctx,
            module,
            tool_name,
            "Access denied: An active company employee profile is required to view your payslips.",
        )

    filters: list[Any] = [
        Payslip.employee_id == ctx.employee_id,
        Payslip.company_id == ctx.company_id,
    ]
    if p.period_month is not None:
        filters.append(Payslip.period_month == p.period_month)
    if p.period_year is not None:
        filters.append(Payslip.period_year == p.period_year)

    total = int((await session.execute(select(func.count(Payslip.id)).where(and_(*filters)))).scalar() or 0)
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(ctx, module, tool_name, "No payslips found for your account.", pagination=pagination)

    offset = (p.page - 1) * p.limit
    slips = list(
        (
            await session.execute(
                select(Payslip)
                .options(
                    load_only(
                        Payslip.id,
                        Payslip.payslip_number,
                        Payslip.period_month,
                        Payslip.period_year,
                        Payslip.currency,
                        Payslip.paid_days,
                        Payslip.lop_days,
                        Payslip.gross_earnings,
                        Payslip.total_deductions,
                        Payslip.net_pay,
                        Payslip.payment_status,
                        Payslip.payment_date,
                        Payslip.status,
                    )
                )
                .where(and_(*filters))
                .order_by(desc(Payslip.period_year), desc(Payslip.period_month))
                .limit(p.limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    bank_row = (
        await session.execute(
            select(EmployeeBankAccount)
            .options(load_only(EmployeeBankAccount.bank_name, EmployeeBankAccount.account_number, EmployeeBankAccount.is_primary))
            .where(EmployeeBankAccount.employee_id == ctx.employee_id)
            .order_by(desc(EmployeeBankAccount.is_primary), desc(EmployeeBankAccount.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    masked_bank = (
        f"{bank_row.bank_name} ({mask_last4(bank_row.account_number)})"
        if bank_row
        else None
    )

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for s in slips:
        period_str = f"{s.period_year}-{s.period_month:02d}"
        gross_v = round(float(s.gross_earnings or 0), 2)
        ded_v = round(float(s.total_deductions or 0), 2)
        net_v = round(float(s.net_pay or 0), 2)
        pay_dt = s.payment_date.isoformat() if s.payment_date else None
        items.append({
            "payslip_number": s.payslip_number,
            "period": period_str,
            "currency": s.currency,
            "paid_days": float(s.paid_days or 0),
            "lop_days": float(s.lop_days or 0),
            "gross_earnings": gross_v,
            "total_deductions": ded_v,
            "net_pay": net_v,
            "payment_status": s.payment_status,
            "payment_date": pay_dt,
            "bank_account_masked": masked_bank,
        })
        table_rows.append([
            period_str,
            s.payslip_number,
            f"{s.currency} {gross_v:,.2f}",
            f"{s.currency} {ded_v:,.2f}",
            f"{s.currency} {net_v:,.2f}",
            s.payment_status,
            pay_dt or "Pending",
        ])

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Retrieved {len(items)} payslip(s) for your account.",
        data={"payslips": items, "total": total},
        tables=[
            ToolTable(
                title="My Payslips",
                headers=["Period", "Payslip #", "Gross", "Deductions", "Net Pay", "Payment Status", "Pay Date"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(items),
    )
