"""Synchronise locked attendance into immutable, approved variable-pay inputs."""
from __future__ import annotations

import calendar
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_UP
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.attendance.models.attendance import Attendance, AttendanceState
from app.models.employee import Employee
from app.models.leave import CompOffLedger
from app.models.payroll import OvertimeEntry, OvertimePolicy, PayrollRun, SalaryStructure
from app.models.payroll_models import Compensation, PayrollPeriod, VariableInput
from app.models.shift import Shift, ShiftAllowancePolicy, ShiftVersion
from app.services.payroll.money import as_decimal, round_paise

_ROUNDING_MAP = {
    "HALF_UP": ROUND_HALF_UP,
    "ROUND_HALF_UP": ROUND_HALF_UP,
    "HALF_EVEN": ROUND_HALF_EVEN,
    "ROUND_HALF_EVEN": ROUND_HALF_EVEN,
    "FLOOR": ROUND_DOWN,
    "ROUND_DOWN": ROUND_DOWN,
    "ROUND_FLOOR": ROUND_DOWN,
    "CEILING": ROUND_UP,
    "ROUND_UP": ROUND_UP,
    "ROUND_CEILING": ROUND_UP,
}
_FINALIZED_RUN_STATUSES = ("APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID")


class AttendanceToPayrollSyncService:
    SOURCE = "ATTENDANCE_LOCK"
    STANDARD_DAYS = Decimal("30")
    HOURS_PER_DAY = Decimal("8")
    OT_TYPES = frozenset({"APPROVED", "PUSHED"})

    @classmethod
    def calculate_overtime_paise(
        cls,
        *,
        basic_monthly_paise: int,
        ot_hours: Any,
        multiplier: Any = Decimal("1.5"),
        gross_monthly_paise: Optional[int] = None,
        use_gross: bool = False,
        working_days: Any = STANDARD_DAYS,
        hours_per_day: Any = HOURS_PER_DAY,
    ) -> int:
        """Calculate OT from hourly Basic (or Gross) using Decimal arithmetic."""
        monthly = gross_monthly_paise if use_gross and gross_monthly_paise is not None else basic_monthly_paise
        hourly = Decimal(int(monthly or 0)) / (as_decimal(working_days) * as_decimal(hours_per_day))
        return round_paise(hourly * as_decimal(ot_hours) * as_decimal(multiplier))

    @staticmethod
    def _period_bounds(period) -> tuple[date, date]:
        if getattr(period, "start_date", None) and getattr(period, "end_date", None):
            return period.start_date, period.end_date
        last = calendar.monthrange(period.period_year, period.period_month)[1]
        return date(period.period_year, period.period_month, 1), date(period.period_year, period.period_month, last)

    @staticmethod
    def _monthly_compensation(comp, salary=None) -> tuple[int, int]:
        if comp is not None:
            basic = int(comp.basic_monthly_paise or 0)
            gross = basic + int(comp.hra_monthly_paise or 0) + int(comp.special_allowance_monthly_paise or 0)
            return basic, gross
        if salary is not None:
            basic = round_paise(as_decimal(salary.basic_monthly) * 100)
            gross = round_paise(sum(as_decimal(getattr(salary, f, 0)) for f in (
                "basic_monthly", "hra_monthly", "special_allowance_monthly", "conveyance_monthly"
            )) * 100)
            return basic, gross
        return 0, 0

    @classmethod
    async def _upsert(
        cls,
        session: AsyncSession,
        *,
        period,
        employee_id: uuid.UUID,
        input_type: str,
        amount_paise: int,
        units: Any = None,
        rate_per_unit_paise: Optional[int] = None,
        description: str,
        now: datetime,
    ) -> VariableInput:
        stmt = select(VariableInput).where(
            VariableInput.period_id == period.id,
            VariableInput.employee_id == employee_id,
            VariableInput.type == input_type,
            VariableInput.source == cls.SOURCE,
        )
        row = (await session.execute(stmt)).scalars().first()
        if row is None:
            row = VariableInput(
                id=uuid.uuid4(),
                employee_id=employee_id,
                company_id=period.company_id,
                period_id=period.id,
                type=input_type,
                amount_paise=int(amount_paise),
                description=description,
                source=cls.SOURCE,
            )
            session.add(row)
        row.amount_paise = int(amount_paise)
        row.units = as_decimal(units) if units is not None else None
        row.rate_per_unit_paise = rate_per_unit_paise
        row.description = description
        row.status = "APPROVED"
        row.is_locked = True
        row.source = cls.SOURCE
        row.approved_at = now
        row.remarks = "Generated and locked by attendance-to-payroll synchronisation"
        await session.flush()
        return row

    @classmethod
    async def sync_on_attendance_lock(
        cls,
        session: AsyncSession,
        period_or_id,
        *,
        commit: bool = True,
    ) -> dict[str, Any]:
        """Aggregate approved OT, eligible shifts and encashed comp-offs.

        Re-running this method is safe: each employee/period/type has one
        system-owned row and its paise value is replaced from source records.
        """
        if isinstance(period_or_id, uuid.UUID):
            period = await session.get(PayrollPeriod, period_or_id)
            if period is None:
                from app.models.payroll import PayCycle
                period = await session.get(PayCycle, period_or_id)
        else:
            period = period_or_id
        if period is None:
            raise ValueError("Payroll period is required for attendance synchronisation")

        start_date, end_date = cls._period_bounds(period)
        now = datetime.now(timezone.utc)
        company_id = period.company_id
        period_calendar_days = max(1, (end_date - start_date).days + 1)

        # Protect finalized/approved/paid payroll runs from retrospective mutation (R21)
        if company_id is not None:
            finalized_run = (
                await session.execute(
                    select(PayrollRun.id)
                    .where(
                        PayrollRun.company_id == company_id,
                        PayrollRun.period_year == period.period_year,
                        PayrollRun.period_month == period.period_month,
                        PayrollRun.status.in_(_FINALIZED_RUN_STATUSES),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if finalized_run is not None:
                raise ValueError(
                    "Cannot synchronize attendance variable inputs: payroll run is already approved, finalized, or paid."
                )

        comp_rows = (await session.execute(
            select(Compensation).where(Compensation.status == "ACTIVE")
        )).scalars().all()
        comp_by_employee = {c.employee_id: c for c in comp_rows if company_id is None or c.company_id == company_id}
        salary_rows = (await session.execute(
            select(SalaryStructure).where(SalaryStructure.is_active == True)  # noqa: E712
        )).scalars().all()
        salary_by_employee = {s.employee_id: s for s in salary_rows if company_id is None or s.company_id == company_id}

        # Approved monthly OT aggregates.  PUSHED is included so a retry after
        # a crash remains idempotent rather than dropping the original input.
        ot_stmt = select(OvertimeEntry).where(
            OvertimeEntry.period_month == period.period_month,
            OvertimeEntry.period_year == period.period_year,
            OvertimeEntry.status.in_(tuple(cls.OT_TYPES)),
        )
        if company_id is not None:
            ot_stmt = ot_stmt.where(OvertimeEntry.company_id == company_id)
        ot_entries = (await session.execute(ot_stmt)).scalars().all()

        policies = (await session.execute(
            select(OvertimePolicy).where(OvertimePolicy.is_active == True)  # noqa: E712
        )).scalars().all()
        employee_ids = {e.employee_id for e in ot_entries}
        employees = {}
        roster_policies = {}
        emp_work_days_map: dict[uuid.UUID, int] = {}
        emp_avg_hours_map: dict[uuid.UUID, Decimal] = {}
        policy_default_work_days = Decimal(str(period_calendar_days))
        policy_default_hours_per_day = cls.HOURS_PER_DAY
        if company_id is not None:
            try:
                from app.attendance.services.roster_compliance_service import (
                    get_effective_roster_policy,
                    preload_roster_policies,
                )

                roster_policies = await preload_roster_policies(session, company_id)
                org_rpol = await get_effective_roster_policy(session, company_id)
                if org_rpol.default_weekly_off_days:
                    off_set = set(org_rpol.default_weekly_off_days)
                    cur_d = start_date
                    wd_cnt = 0
                    while cur_d <= end_date:
                        if cur_d.weekday() not in off_set:
                            wd_cnt += 1
                        cur_d = date.fromordinal(cur_d.toordinal() + 1)
                    if wd_cnt > 0:
                        policy_default_work_days = Decimal(wd_cnt)
                if org_rpol.max_daily_hours:
                    policy_default_hours_per_day = as_decimal(org_rpol.max_daily_hours)
            except Exception:
                roster_policies = {}

        if employee_ids:
            employees = {e.id: e for e in (await session.execute(select(Employee).where(Employee.id.in_(employee_ids)))).scalars().all()}
            if company_id is not None and employees:
                try:
                    from app.attendance.services.shift_service import ShiftService

                    resolved_ot_map = await ShiftService(session).resolve_for_employees_range(
                        company_id,
                        list(employees.values()),
                        start_date,
                        end_date,
                        respect_finalized_attendance=False,
                    )
                    for eid, rs_list in resolved_ot_map.items():
                        work_list = [r for r in rs_list if not r.is_off and not r.is_holiday and not r.is_unassigned]
                        if work_list:
                            emp_work_days_map[eid] = len(work_list)
                            tot_hrs = sum(Decimal(str(r.scheduled_net_hours or 0)) for r in work_list)
                            if tot_hrs > Decimal("0"):
                                emp_avg_hours_map[eid] = (tot_hrs / Decimal(len(work_list))).quantize(
                                    Decimal("0.01"), rounding=ROUND_HALF_UP
                                )
                except Exception:
                    pass

        totals: dict[uuid.UUID, dict[str, Any]] = {}
        for entry in ot_entries:
            emp = employees.get(entry.employee_id)
            comp = comp_by_employee.get(entry.employee_id)
            basic, gross = cls._monthly_compensation(comp, salary_by_employee.get(entry.employee_id))
            applicable = [p for p in policies if (p.company_id is None or p.company_id == company_id)]
            if emp is not None:
                specific = [p for p in applicable if
                            (p.applicable_role is None or p.applicable_role == getattr(emp, "role", None))
                            and (p.applicable_grade is None or p.applicable_grade == getattr(emp, "grade", None))]
                if specific:
                    applicable = specific
            # Tenant-specific and role/grade-specific policies take precedence
            # over global/generic rows; UUID is a deterministic final tie-break.
            applicable.sort(key=lambda p: (
                p.company_id != company_id,
                int(p.applicable_role is None) + int(p.applicable_grade is None),
                str(p.id),
            ))
            policy = applicable[0] if applicable else None
            multiplier = policy.rate_multiplier if policy else Decimal("1.5")
            rate_base = str(getattr(policy, "rate_base", "BASIC") or "BASIC").upper()
            use_gross = rate_base in {"GROSS", "GROSS_SALARY", "GROSS_MONTHLY"}
            hours = entry.adjusted_hours if entry.adjusted_hours is not None else entry.ot_hours
            emp_w_days = getattr(policy, "working_days", None) or emp_work_days_map.get(entry.employee_id) or policy_default_work_days
            emp_h_per_day = getattr(policy, "hours_per_day", None) or emp_avg_hours_map.get(entry.employee_id) or policy_default_hours_per_day
            amount = cls.calculate_overtime_paise(
                basic_monthly_paise=basic,
                gross_monthly_paise=gross,
                ot_hours=hours or 0,
                multiplier=multiplier,
                use_gross=use_gross,
                working_days=emp_w_days,
                hours_per_day=emp_h_per_day,
            )
            bucket = totals.setdefault(entry.employee_id, {"OVERTIME": 0, "SHIFT_ALLOWANCE": 0, "COMP_OFF_ENCASHMENT": 0, "ot_hours": Decimal("0"), "shift_days": Decimal("0"), "comp_off_days": Decimal("0"), "ot_rate": 0})
            bucket["OVERTIME"] += amount
            bucket["ot_hours"] += as_decimal(hours or 0)
            bucket["ot_rate"] = round_paise(Decimal(amount) / as_decimal(hours)) if hours else 0

        # Shift allowances are earned per eligible attended day.
        att_stmt = (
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
                    Attendance.shift_id,
                    Attendance.shift_version_id,
                    Attendance.shift_name,
                    Attendance.night_premium_percent,
                    Attendance.is_off_day_work,
                    Attendance.is_holiday_work,
                )
            )
            .where(Attendance.date >= start_date, Attendance.date <= end_date)
        )
        if company_id is not None:
            att_stmt = att_stmt.where(Attendance.company_id == company_id)
        attendance_rows = (await session.execute(att_stmt)).scalars().all()
        policy_stmt = select(ShiftAllowancePolicy).where(ShiftAllowancePolicy.is_active == True)  # noqa: E712
        if company_id is not None:
            policy_stmt = policy_stmt.where(
                (ShiftAllowancePolicy.company_id == company_id) | (ShiftAllowancePolicy.company_id.is_(None))
            )
        shift_policies = (await session.execute(policy_stmt)).scalars().all()
        shift_cache: dict[uuid.UUID, Shift | None] = {}
        shift_versions_cache: dict[uuid.UUID, list[ShiftVersion]] = {}
        shift_ver_by_id: dict[uuid.UUID, ShiftVersion] = {}
        att_emp_ids = {a.employee_id for a in attendance_rows} - set(employees.keys())
        if att_emp_ids:
            extra_emps = (await session.execute(select(Employee).where(Employee.id.in_(att_emp_ids)))).scalars().all()
            for ex in extra_emps:
                employees[ex.id] = ex
        for attendance in attendance_rows:
            # Only count verified attendance for payroll
            if not attendance.verified:
                continue
            if str(attendance.status or "").upper() in {"ABSENT", "CANCELLED", "REJECTED"}:
                continue
            # Skip records with correction pending
            if attendance.attendance_state in (AttendanceState.CORRECTION_PENDING,):
                continue
            shift = None
            matched_ver = None
            is_night_on_date = False
            att_ver_id = getattr(attendance, "shift_version_id", None)
            if att_ver_id:
                if att_ver_id not in shift_ver_by_id:
                    v_obj = await session.get(ShiftVersion, att_ver_id)
                    if v_obj is not None and (company_id is None or v_obj.company_id == company_id):
                        shift_ver_by_id[att_ver_id] = v_obj
                matched_ver = shift_ver_by_id.get(att_ver_id)
            if attendance.shift_id:
                if attendance.shift_id not in shift_cache:
                    s_obj = await session.get(Shift, attendance.shift_id)
                    if s_obj is not None and company_id is not None and s_obj.company_id != company_id:
                        s_obj = None
                    shift_cache[attendance.shift_id] = s_obj
                    if s_obj is not None:
                        try:
                            async with session.begin_nested():
                                sv_rows = (
                                    await session.execute(
                                        select(ShiftVersion)
                                        .where(
                                            ShiftVersion.shift_id == s_obj.id,
                                            ShiftVersion.company_id == s_obj.company_id,
                                        )
                                        .order_by(ShiftVersion.effective_from.desc(), ShiftVersion.version_number.desc())
                                    )
                                ).scalars().all()
                            shift_versions_cache[attendance.shift_id] = list(sv_rows)
                        except Exception:
                            shift_versions_cache[attendance.shift_id] = []
                shift = shift_cache[attendance.shift_id]
                if shift is not None:
                    # Prefer explicit attendance.shift_version_id snapshot, then effective-dated ShiftVersion (R08/R21)
                    att_d = attendance.date
                    if matched_ver is None:
                        matched_ver = next(
                            (
                                v
                                for v in shift_versions_cache.get(shift.id, [])
                                if v.effective_from <= att_d and (v.effective_to is None or v.effective_to >= att_d)
                            ),
                            None,
                        )
                    is_night_on_date = bool(
                        matched_ver.is_night_shift if matched_ver is not None else shift.is_night_shift
                    )
            names = {str(attendance.shift_name or "").upper(), str(getattr(shift, "code", "") or "").upper(), str(getattr(shift, "name", "") or "").upper()}
            if is_night_on_date:
                names.add("NIGHT")
            if attendance.is_off_day_work:
                names.add("WEEKEND")
            if attendance.is_holiday_work:
                names.add("HOLIDAY")
            candidates = []
            for policy in shift_policies:
                if policy.company_id is not None and policy.company_id != company_id:
                    continue
                if policy.effective_from and policy.effective_from > attendance.date:
                    continue
                if policy.effective_to and policy.effective_to < attendance.date:
                    continue
                if policy.shift_id and policy.shift_id == attendance.shift_id:
                    candidates.append(policy)
                elif not policy.shift_id and str(policy.shift_type).upper() in names:
                    candidates.append(policy)
            # A shift-specific rule wins over a general type rule; otherwise the first deterministic policy.
            candidates.sort(key=lambda p: (p.shift_id is None, str(p.id)))
            policy = candidates[0] if candidates else None
            allowance_paise = int(policy.allowance_paise or 0) if policy is not None else 0

            # Compute Decimal night-shift premium from snapshot / shift version / shift (R12)
            night_premium_paise = 0
            emp_obj = employees.get(attendance.employee_id)
            night_enabled = True
            rounding_mode = ROUND_HALF_UP
            if roster_policies and company_id is not None:
                from app.attendance.services.roster_compliance_service import select_policy_for_employee

                eff_rp = select_policy_for_employee(
                    roster_policies,
                    company_id,
                    branch_id=getattr(emp_obj, "branch_id", None) if emp_obj else None,
                    department_id=getattr(emp_obj, "department_id", None) if emp_obj else None,
                )
                night_enabled = bool(eff_rp.night_premium_enabled)
                rounding_mode = _ROUNDING_MAP.get(str(eff_rp.night_premium_rounding or "").upper(), ROUND_HALF_UP)

            raw_pct = getattr(attendance, "night_premium_percent", None)
            if raw_pct is None and matched_ver is not None:
                raw_pct = getattr(matched_ver, "night_premium_percent", None)
            if raw_pct is None and shift is not None:
                raw_pct = getattr(shift, "night_premium_percent", None)
            pct_dec = Decimal(str(raw_pct or 0))
            fixed_night = (
                getattr(matched_ver, "night_premium_fixed_paise", None)
                if matched_ver is not None
                else None
            )
            if fixed_night is None and shift is not None:
                fixed_night = getattr(shift, "night_premium_fixed_paise", None)

            if night_enabled and (is_night_on_date or pct_dec > Decimal("0") or (fixed_night or 0) > 0):
                if fixed_night:
                    night_premium_paise += int(fixed_night)
                if pct_dec > Decimal("0"):
                    basic_m, _gross_m = cls._monthly_compensation(
                        comp_by_employee.get(attendance.employee_id),
                        salary_by_employee.get(attendance.employee_id),
                    )
                    if basic_m > 0:
                        denom_days = Decimal(str(emp_work_days_map.get(attendance.employee_id) or policy_default_work_days))
                        daily_basic = Decimal(basic_m) / max(Decimal("1"), denom_days)
                        raw_paise = daily_basic * (pct_dec / Decimal("100"))
                        night_premium_paise += int(raw_paise.quantize(Decimal("1"), rounding=rounding_mode))

            total_day_shift_paise = allowance_paise + night_premium_paise
            if total_day_shift_paise <= 0 and policy is None:
                continue

            bucket = totals.setdefault(attendance.employee_id, {"OVERTIME": 0, "SHIFT_ALLOWANCE": 0, "COMP_OFF_ENCASHMENT": 0, "ot_hours": Decimal("0"), "shift_days": Decimal("0"), "comp_off_days": Decimal("0"), "ot_rate": 0})
            bucket["SHIFT_ALLOWANCE"] += total_day_shift_paise
            bucket["shift_days"] += Decimal("1")

        comp_stmt = select(CompOffLedger).where(CompOffLedger.status == "ENCASHED")
        if company_id is not None:
            comp_stmt = comp_stmt.where(CompOffLedger.company_id == company_id)
        comp_offs = (await session.execute(comp_stmt)).scalars().all()
        for credit in comp_offs:
            effective_date = credit.encashed_at.date() if credit.encashed_at else credit.worked_date
            if not (start_date <= effective_date <= end_date):
                continue
            bucket = totals.setdefault(credit.employee_id, {"OVERTIME": 0, "SHIFT_ALLOWANCE": 0, "COMP_OFF_ENCASHMENT": 0, "ot_hours": Decimal("0"), "shift_days": Decimal("0"), "comp_off_days": Decimal("0"), "ot_rate": 0})
            encashment_paise = int(credit.encashment_amount_paise or 0)
            if encashment_paise == 0:
                # Older comp-off rows recorded only the credit days.  Use the
                # same deterministic gross/30 daily-rate fallback as arrears.
                _basic, gross = cls._monthly_compensation(
                    comp_by_employee.get(credit.employee_id), salary_by_employee.get(credit.employee_id)
                )
                comp_days_denom = Decimal(str(emp_work_days_map.get(credit.employee_id) or policy_default_work_days or cls.STANDARD_DAYS))
                encashment_paise = round_paise(Decimal(gross) / max(Decimal("1"), comp_days_denom) * as_decimal(credit.credit_days or 0))
            bucket["COMP_OFF_ENCASHMENT"] += encashment_paise
            bucket["comp_off_days"] += as_decimal(credit.credit_days or 0)

        rows: list[VariableInput] = []
        for employee_id, bucket in totals.items():
            for input_type, units, rate, description in (
                ("OVERTIME", bucket["ot_hours"], bucket["ot_rate"], "Attendance-lock approved overtime"),
                ("SHIFT_ALLOWANCE", bucket["shift_days"], None, "Attendance-lock eligible shift allowance"),
                ("COMP_OFF_ENCASHMENT", bucket["comp_off_days"], None, "Attendance-lock comp-off encashment"),
            ):
                # Do not create empty rows for employees who only have another
                # kind of input; existing system rows are zeroed to avoid stale
                # values when a source approval is reversed.
                existing = (await session.execute(select(VariableInput).where(
                    VariableInput.period_id == period.id,
                    VariableInput.employee_id == employee_id,
                    VariableInput.type == input_type,
                    VariableInput.source == cls.SOURCE,
                ))).scalars().first()
                if bucket[input_type] == 0 and existing is None:
                    continue
                rows.append(await cls._upsert(
                    session, period=period, employee_id=employee_id, input_type=input_type,
                    amount_paise=bucket[input_type], units=units, rate_per_unit_paise=rate,
                    description=description, now=now,
                ))

        # Mark OT as pushed only after all variable rows have been flushed.
        for entry in ot_entries:
            if entry.status == "APPROVED":
                entry.status = "PUSHED"
        if commit:
            await session.commit()
        return {
            "period_id": str(period.id),
            "employee_count": len(totals),
            "variable_input_count": len(rows),
            "overtime_paise": sum(int(b["OVERTIME"]) for b in totals.values()),
            "shift_allowance_paise": sum(int(b["SHIFT_ALLOWANCE"]) for b in totals.values()),
            "comp_off_encashment_paise": sum(int(b["COMP_OFF_ENCASHMENT"]) for b in totals.values()),
            "variable_input_ids": [str(r.id) for r in rows],
        }

    @classmethod
    async def sync_period_inputs(
        cls,
        session: AsyncSession,
        period_or_id,
        *,
        commit: bool = True,
    ) -> dict[str, Any]:
        """Full idempotent synchronization across Attendance, Leave, Timesheets, and Approved Expenses."""
        from app.models.leave import LeaveRequest
        from app.models.payroll import AdvanceLoan, ReimbursementClaim
        from app.models.timesheet import Timesheet, TimesheetEntry
        from app.services.payroll.money import rupees_to_paise

        if isinstance(period_or_id, uuid.UUID):
            period = await session.get(PayrollPeriod, period_or_id)
        else:
            period = period_or_id
        if period is None:
            raise ValueError("Payroll period is required for input synchronization.")

        att_summary = await cls.sync_on_attendance_lock(session, period, commit=False)
        start_date, end_date = cls._period_bounds(period)
        cutoff_date = getattr(period, "processing_date", None) or end_date
        effective_end = min(end_date, cutoff_date) if cutoff_date >= start_date else end_date
        company_id = period.company_id
        now = datetime.now(timezone.utc)

        # 1. Approved ReimbursementClaims (deduplicated via source_reference = REIMB:{claim.id})
        reimb_stmt = (
            select(ReimbursementClaim)
            .join(Employee, Employee.id == ReimbursementClaim.employee_id)
            .where(
                ReimbursementClaim.status == "APPROVED",
                ReimbursementClaim.payout_mode == "CYCLE",
                ReimbursementClaim.paid_at.is_(None),
                ReimbursementClaim.claim_date >= start_date,
                ReimbursementClaim.claim_date <= effective_end,
            )
        )
        if company_id is not None:
            reimb_stmt = reimb_stmt.where(
                ReimbursementClaim.company_id == company_id,
                Employee.company_id == company_id,
            )
        claims_rows = (await session.execute(reimb_stmt)).scalars().all()
        synced_reimb_count = 0
        synced_reimb_paise = 0
        skipped_duplicate_reimb = 0
        for claim in claims_rows:
            src_ref = f"REIMB:{claim.id}"
            existing_ref = (
                await session.execute(
                    select(VariableInput.id).where(
                        VariableInput.company_id == company_id,
                        VariableInput.source_reference == src_ref,
                        VariableInput.status != "CANCELLED",
                    ).limit(1)
                )
            ).scalar_one_or_none()
            if existing_ref is not None:
                skipped_duplicate_reimb += 1
                continue
            amt_paise = rupees_to_paise(claim.amount)
            if amt_paise <= 0:
                continue
            vi = VariableInput(
                id=uuid.uuid4(),
                employee_id=claim.employee_id,
                company_id=company_id,
                period_id=period.id,
                type="reimbursement",
                amount_paise=amt_paise,
                description=f"Expense claim reimbursement: {claim.category} ({claim.merchant or claim.claim_date})",
                source="EXPENSE_SYNC",
                source_reference=src_ref,
                effective_date=claim.claim_date,
                status="APPROVED",
                is_locked=False,
                approved_at=claim.approved_at or now,
                approved_by=claim.approved_by,
                remarks=f"Synced approved expense claim {claim.id}",
            )
            session.add(vi)
            claim.status = "QUEUED"
            claim.payment_reference = f"PERIOD:{period.id}"
            synced_reimb_count += 1
            synced_reimb_paise += amt_paise

        # 2. Approved Timesheets within period (summary + OT hours only if no OvertimeEntry already present)
        ts_stmt = (
            select(Timesheet)
            .join(Employee, Employee.id == Timesheet.employee_id)
            .where(
                Timesheet.status == "APPROVED",
                Timesheet.week_start_date >= start_date,
                Timesheet.week_start_date <= effective_end,
            )
        )
        if company_id is not None:
            ts_stmt = ts_stmt.where(Employee.company_id == company_id)
        approved_timesheets = (await session.execute(ts_stmt)).scalars().all()
        approved_ts_hours = Decimal("0")
        for ts in approved_timesheets:
            entries = (
                await session.execute(select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id))
            ).scalars().all()
            for te in entries:
                approved_ts_hours += (
                    as_decimal(te.monday_hours)
                    + as_decimal(te.tuesday_hours)
                    + as_decimal(te.wednesday_hours)
                    + as_decimal(te.thursday_hours)
                    + as_decimal(te.friday_hours)
                    + as_decimal(te.saturday_hours)
                    + as_decimal(te.sunday_hours)
                )

        # 3. Leave & Pending Warnings
        pending_leaves_q = (
            select(LeaveRequest.id)
            .join(Employee, Employee.id == LeaveRequest.employee_id)
            .where(
                LeaveRequest.status == "PENDING",
                LeaveRequest.start_date <= effective_end,
                LeaveRequest.end_date >= start_date,
            )
        )
        approved_unpaid_leaves_q = (
            select(LeaveRequest.id)
            .join(Employee, Employee.id == LeaveRequest.employee_id)
            .where(
                LeaveRequest.status == "APPROVED",
                LeaveRequest.start_date <= effective_end,
                LeaveRequest.end_date >= start_date,
                LeaveRequest.leave_type.ilike("%unpaid%") | LeaveRequest.leave_type.ilike("%lop%"),
            )
        )
        pending_expenses_q = select(ReimbursementClaim.id).where(
            ReimbursementClaim.status.in_(("SUBMITTED", "CHANGES_REQUESTED")),
            ReimbursementClaim.claim_date <= effective_end,
        )
        active_loans_q = select(AdvanceLoan.id).where(AdvanceLoan.status == "ACTIVE")
        if company_id is not None:
            pending_leaves_q = pending_leaves_q.where(Employee.company_id == company_id)
            approved_unpaid_leaves_q = approved_unpaid_leaves_q.where(Employee.company_id == company_id)
            pending_expenses_q = pending_expenses_q.where(ReimbursementClaim.company_id == company_id)
            active_loans_q = active_loans_q.where(AdvanceLoan.company_id == company_id)

        pending_leaves_count = len((await session.execute(pending_leaves_q)).scalars().all())
        approved_unpaid_leaves_count = len((await session.execute(approved_unpaid_leaves_q)).scalars().all())
        pending_expenses_count = len((await session.execute(pending_expenses_q)).scalars().all())
        active_loans_count = len((await session.execute(active_loans_q)).scalars().all())

        await session.flush()
        if commit:
            await session.commit()

        return {
            **att_summary,
            "reimbursements_synced_count": synced_reimb_count,
            "reimbursements_synced_paise": synced_reimb_paise,
            "duplicate_reimbursements_skipped": skipped_duplicate_reimb,
            "approved_timesheet_count": len(approved_timesheets),
            "approved_timesheet_hours": float(approved_ts_hours),
            "approved_unpaid_leaves_count": approved_unpaid_leaves_count,
            "active_loans_count": active_loans_count,
            "warnings": {
                "pending_leave_requests": pending_leaves_count,
                "pending_expense_claims": pending_expenses_count,
            },
        }

    # Common aliases used by jobs and API integrations.
    sync = sync_on_attendance_lock
    sync_period = sync_on_attendance_lock


AttendanceToPayrollService = AttendanceToPayrollSyncService
