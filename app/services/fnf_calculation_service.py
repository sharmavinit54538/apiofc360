"""Full & Final Settlement (FNF) and Gratuity calculation service."""
from __future__ import annotations

import calendar
import logging
import uuid
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.employee import Employee
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.exit import AssetReturn, EmployeeExit, FnfSettlement
from app.models.payroll import (
    AdvanceLoan,
    AdvanceLoanInstallment,
    BonusAward,
    EmployeeInvestmentDeclaration,
    Payslip,
    PayrollAttendanceInput,
    PayrollRun,
    ReimbursementClaim,
    SalaryStructure,
    StatutoryComplianceConfig,
)
from app.models.payroll_models import (
    ArrearLedger,
    Compensation,
    PayrollPeriod,
    PayrollRunEmployee,
    PayrollFinancialSource,
    PayrollFinancialReservation,
    VariableInput,
)
from app.services.payroll.attendance_integration_service import _is_unpaid_leave_type, _table_available
from app.services.payroll.compensation_service import CompensationService
from app.services.payroll.money import as_decimal, paise_to_rupees, round_paise, rupees_to_paise
from app.services.payroll.statutory_service import StatutoryService
from app.services.payroll.tax_regime_resolver import resolve_tax_regime

from app.services.payroll.fnf_remaining_source_evidence import (
    BONUS_TYPES, REIMBURSEMENT_TYPES, LOAN_TYPES, exact_paise,
    leave_evidence, loan_evidence, award_hold,
)

logger = logging.getLogger(__name__)


class FnfCalculationService:
    """Calculates statutory gratuity, leave encashment, pending salary, and recoveries for employee exit."""

    #: `Employee.employment_type` values that qualify for pro-rata gratuity
    #: without the 5-year minimum tenure (fixed-term contract employees).
    FIXED_TERM_EMPLOYMENT_TYPES = frozenset({"FIXED_TERM", "FIXED_TERM_CONTRACT"})

    def __init__(self, db: AsyncSession):
        self.db = db

    @classmethod
    def is_fixed_term(cls, employment_type: Optional[str]) -> bool:
        """Whether the employee is engaged on a fixed-term contract."""
        if not employment_type:
            return False
        return str(employment_type).strip().upper() in cls.FIXED_TERM_EMPLOYMENT_TYPES

    @classmethod
    def enforce_settlement_maker_checker(
        cls,
        session: AsyncSession,
        *,
        settlement,
        approver_id,
        actor_role: Optional[str] = None,
        action: str = "APPROVE",
    ):
        """Strict maker-checker guard for Full & Final settlements.

        Delegates to the shared payroll permission helper so a
        ``FullAndFinalSettlement`` can never be approved by the user who created or
        processed it.  Raises ``ForbiddenException`` (HTTP 403) with error code
        ``MAKER_CHECKER_VIOLATION`` and writes an immutable ``PayrollAuditService``
        record when the tenant's
        ``StatutoryComplianceConfig.payroll_maker_checker_enforced`` is ``True``.
        """
        from app.api.payroll.permissions import enforce_maker_checker

        maker_ids = []
        for attr in ("created_by", "processed_by"):
            value = getattr(settlement, attr, None)
            if value is None:
                continue
            try:
                parsed = value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
            except (ValueError, AttributeError, TypeError):
                continue
            if parsed not in maker_ids:
                maker_ids.append(parsed)

        return enforce_maker_checker(
            session,
            entity_type="FullAndFinalSettlement",
            entity_id=settlement.id,
            company_id=settlement.company_id,
            maker_ids=maker_ids,
            approver_id=approver_id,
            actor_role=actor_role,
            action=action,
            before_status=getattr(settlement, "status", None),
        )

    @staticmethod
    def _calculate_completed_years(joining_date: date, last_working_date: date) -> tuple[int, bool]:
        """Calendar service estimate; six months means calendar months."""
        from app.services.payroll.fnf_gratuity_values import service_years
        return service_years(joining_date, last_working_date)

    @staticmethod
    def compute_gratuity(
        basic_monthly: Decimal,
        joining_date: Optional[date],
        last_working_date: Optional[date],
        min_years_required: int = 5,
        employment_type: Optional[str] = None,
        fixed_term_pro_rata: bool = True,
        da_monthly: Decimal = Decimal("0.00"),
        gratuity_ceiling: Decimal = Decimal("2000000.00"),
    ) -> Decimal:
        """Provisional gratuity estimate, not payment authority."""
        from app.services.payroll.fnf_gratuity_values import gratuity_estimate
        return gratuity_estimate(basic_monthly, da_monthly, joining_date, last_working_date,
            min_years=min_years_required, employment_type=employment_type,
            fixed_term_pro_rata=fixed_term_pro_rata, ceiling=gratuity_ceiling)

    @staticmethod
    def compute_leave_encashment(
        unused_leave_days: Decimal,
        basic_monthly: Decimal,
        basis: str = "BASIC",
        gross_monthly: Decimal | None = None,
        divisor: int = 30,
    ) -> Decimal:
        """Encash using selectable Basic/Gross and a 26/30-day divisor."""
        normalized_basis = str(basis or "BASIC").upper()
        if normalized_basis not in {"BASIC", "GROSS"}:
            raise ValueError("Leave encashment basis must be BASIC or GROSS.")
        if divisor not in {26, 30}:
            raise ValueError("Leave encashment divisor must be 26 or 30.")
        from app.services.payroll.encashment_review_values import quote
        if unused_leave_days == 0:
            return Decimal("0.00")
        if normalized_basis == "GROSS" and gross_monthly is None:
            raise ValueError("GROSS encashment requires a gross wage; BASIC fallback is not permitted.")
        monthly = gross_monthly if normalized_basis == "GROSS" else basic_monthly
        return paise_to_rupees(quote(unused_leave_days, monthly, divisor))

    @staticmethod
    def compute_notice_recovery(
        required_notice_days: int,
        actual_notice_days: int,
        basic_monthly: Decimal,
        waived: bool = False,
        buyout: bool = False,
        divisor: int = 30,
    ) -> tuple[Decimal, Decimal]:
        """Compute notice recovery/payout; waiver clears only shortfall recovery.

        Buyout keeps the shortfall recovery (the employee buys out unserved
        notice), while the explicit ``buyout`` argument documents that choice.
        """
        shortfall_days = max(0, required_notice_days - actual_notice_days)
        surplus_days = max(0, actual_notice_days - required_notice_days)
        if divisor not in {26, 30}:
            raise ValueError("Notice divisor must be 26 or 30.")
        per_day_salary = basic_monthly / Decimal(str(divisor))

        recovery = Decimal("0.00") if waived else (Decimal(str(shortfall_days)) * per_day_salary).quantize(Decimal("0.01"))
        payout = (Decimal(str(surplus_days)) * per_day_salary).quantize(Decimal("0.01"))
        return recovery, payout

    @staticmethod
    def _classify_preview_ownership(source, reservation, business_row, employee):
        """Classify a whole-source registry claim; never infer bank payment.

        A conflicting claim is withheld too. This is preview evidence only,
        not a reservation, a reversal, or authorization to settle.
        """
        expected_period = (business_row.target_period_id
                           if source.source_type == "ARREAR" else business_row.period_id)
        amount = business_row.amount_paise
        if (source.company_id != employee.company_id or source.employee_id != employee.id
                or source.legal_entity_id != employee.legal_entity_id
                or source.currency != "INR" or source.amount_paise != amount
                or (expected_period is not None and source.payroll_period_id != expected_period)
                or reservation.company_id != employee.company_id
                or reservation.employee_id != employee.id
                or reservation.currency != "INR"
                or reservation.reserved_amount_paise != amount
                or reservation.status not in {"RESERVED", "CONSUMED"}
                or (reservation.status == "CONSUMED" and reservation.consumed_amount_paise != amount)
                or (reservation.status == "RESERVED" and reservation.consumed_amount_paise != 0)
                or not ((reservation.owner_type == "PAYROLL_RUN" and reservation.payroll_run_id is not None
                         and reservation.fnf_settlement_id is None)
                        or (reservation.owner_type == "FNF_SETTLEMENT" and reservation.fnf_settlement_id is not None
                            and reservation.payroll_run_id is None))):
            return "REGISTRY_SCOPE_OR_AMOUNT_CONFLICT"
        return "ALREADY_POSTED" if reservation.status == "CONSUMED" else "ALREADY_RESERVED"

    async def _preview_source_holds(self, *, employee, source_type, business_rows):
        """Read active claims before aggregating candidate amounts.

        Missing claims do not prove historical ownership or eligibility. No
        locks or writes: finalization must revalidate all sources transactionally.
        Look up the canonical company/type/row identity, even if employee
        attribution was corrupted; do not disclose another employee's data.
        """
        candidates = {row.id: row for row in business_rows if row.amount_paise}
        if not candidates:
            return {}, set()
        if not (await _table_available(self.db, "payroll_financial_sources")
                and await _table_available(self.db, "payroll_financial_reservations")):
            return {}, {"FINANCIAL_REGISTRY_UNAVAILABLE"}
        result = await self.db.execute(
            select(PayrollFinancialSource, PayrollFinancialReservation)
            .join(PayrollFinancialReservation,
                  PayrollFinancialReservation.financial_source_id == PayrollFinancialSource.id)
            .where(PayrollFinancialSource.company_id == employee.company_id,
                   PayrollFinancialSource.source_type == source_type,
                   PayrollFinancialSource.source_id.in_(list(candidates)),
                   PayrollFinancialReservation.status.in_(("RESERVED", "CONSUMED")))
        )
        holds = {}
        issues = set()
        for source, reservation in result.all():
            row = candidates[source.source_id]
            reason = self._classify_preview_ownership(source, reservation, row, employee)
            if row.id in holds:
                reason = "REGISTRY_SCOPE_OR_AMOUNT_CONFLICT"
            holds[row.id] = reason
            issues.add("FINANCIAL_SOURCE_ALREADY_OWNED")
            if reason == "REGISTRY_SCOPE_OR_AMOUNT_CONFLICT":
                issues.add("FINANCIAL_SOURCE_REGISTRY_CONFLICT")
        return holds, issues

    async def calculate_settlement_for_employee(
        self,
        *,
        employee_id: uuid.UUID,
        last_working_date: date,
        resignation_date: Optional[date] = None,
        exit_id: Optional[uuid.UUID] = None,
        exit_obj: Optional[EmployeeExit] = None,
        required_notice_days: Optional[int] = None,
        served_notice_days: Optional[int] = None,
        leave_basis: str | None = None,
        leave_divisor: int | None = None,
        da_monthly: Decimal | None = None,
        notice_waived: bool | None = None,
        notice_buyout: bool | None = None,
        unpaid_salary: Decimal | None = None,
        arrears: Decimal | None = None,
        variable_bonus: Decimal | None = None,
        asset_recovery_override: Decimal | None = None,
        other_deductions_override: Decimal | None = None,
    ) -> dict[str, Any]:
        """Compute complete itemized Indian FnF settlement in exact Decimal & integer paise (P-05)."""

        emp = (
            await self.db.execute(
                select(Employee).where(
                    Employee.id == employee_id,
                    Employee.is_deleted.is_(False),
                )
            )
        ).scalar_one_or_none()

        if emp is None:
            raise ValueError(
                "Employee not found for FnF calculation."
            )

        company_id = emp.company_id
        sources: list[dict[str, Any]] = []
        blockers: set[str] = set()
        withheld_sources: list[dict[str, Any]] = []

        def withhold_source(kind, row, reason, *, amount_paise=None, evidence=None):
            item = {
                "type": kind, "id": str(row.id),
                "amount_paise": row.amount_paise if amount_paise is None else amount_paise,
                "reason": reason, "payment_verified": False,
            }
            if evidence is not None:
                item["evidence"] = evidence
            withheld_sources.append(item)

        def record_source(kind, row, amount_paise, period=None, *, evidence=None):
            sources.append({
                "type": kind, "id": str(row.id),
                "employee_id": str(emp.id), "company_id": str(company_id),
                "amount_paise": int(amount_paise),
                "period": str(period) if period is not None else None,
                "status": str(getattr(row, "status", "") or ""),
                "updated_at": str(getattr(row, "updated_at", "") or ""),
            })
            if evidence is not None:
                sources[-1]["evidence"] = evidence

        if company_id is None:
            raise ValueError(
                "Employee organization is missing."
            )

        if emp.joining_date is None:
            raise ValueError(
                "Employee joining date is missing."
            )

        if last_working_date < emp.joining_date:
            raise ValueError(
                "Last working date cannot be before joining date."
            )

        if exit_id is not None and exit_obj is None:
            exit_obj = (
                await self.db.execute(
                    select(EmployeeExit).where(
                        EmployeeExit.id == exit_id,
                        EmployeeExit.employee_id == emp.id,
                        EmployeeExit.company_id == company_id,
                        EmployeeExit.is_deleted.is_(False),
                    )
                )
            ).scalar_one_or_none()

            if exit_obj is None:
                raise ValueError(
                    "Valid linked exit request not found."
                )

        if exit_obj is not None:
            if exit_obj.is_deleted:
                raise ValueError("Exit request has been deleted.")

            if exit_id is not None and exit_obj.id != exit_id:
                raise ValueError("Exit ID mismatch.")

            if exit_obj.employee_id != emp.id:
                raise ValueError("Exit employee mismatch.")

            if exit_obj.company_id != company_id:
                raise ValueError("Exit organization mismatch.")

            if exit_obj.last_working_date != last_working_date:
                raise ValueError("Exit last working date mismatch.")

            if exit_obj.status in {
                "CANCELLED",
                "MANAGER_REJECTED",
                "HR_REJECTED",
            }:
                raise ValueError(
                    "FnF cannot be calculated for a "
                    "cancelled or rejected exit."
                )

            exit_id = exit_obj.id

        for name, value in {
            "da_monthly": da_monthly, "unpaid_salary": unpaid_salary,
            "arrears": arrears, "variable_bonus": variable_bonus,
            "asset_recovery_override": asset_recovery_override,
            "other_deductions_override": other_deductions_override,
        }.items():
            if value is not None:
                amount = as_decimal(value)
                if not amount.is_finite() or amount < 0:
                    raise ValueError(f"Invalid financial override: {name}.")
                blockers.add("MANUAL_OVERRIDE_REQUIRES_AUTHORIZED_RECONCILIATION")
        if any(v is not None for v in (leave_basis, leave_divisor, notice_waived, notice_buyout)):
            blockers.add("MANUAL_OVERRIDE_REQUIRES_AUTHORIZED_RECONCILIATION")

        # 1. Resolve effective-dated Compensation first, falling back to SalaryStructure
        comp: Optional[Compensation] = None

        if await _table_available(self.db, "compensations"):
            comp_rows = list(
                (
                    await self.db.execute(
                        select(Compensation).where(
                            Compensation.employee_id == emp.id,
                            Compensation.company_id == company_id,
                            Compensation.status.in_(
                                ("ACTIVE", "SCHEDULED", "SUPERSEDED")
                            ),
                        )
                    )
                ).scalars().all()
            )

            segs = CompensationService.resolve_period_compensation_segments(
                comp_rows,
                last_working_date,
                last_working_date,
            )

            if segs:
                comp = segs[-1][0]

        sal_struct = (
            await self.db.execute(
                select(SalaryStructure)
                .where(
                    SalaryStructure.employee_id == emp.id,
                    SalaryStructure.company_id == company_id,
                    SalaryStructure.is_active.is_(True),
                    SalaryStructure.effective_from <= last_working_date,
                    or_(
                        SalaryStructure.effective_to.is_(None),
                        SalaryStructure.effective_to >= last_working_date,
                    ),
                )
                .order_by(
                    SalaryStructure.effective_from.desc()
                )
            )
        ).scalars().first()

        if comp is not None:
            if str(comp.currency or "INR").upper() != "INR":
                raise ValueError("Non-INR compensation requires currency reconciliation.")
            if sal_struct is not None:
                blockers.add("MIXED_COMPENSATION_ALLOWANCES_REQUIRE_RECONCILIATION")
            basic_monthly = paise_to_rupees(
                int(comp.basic_monthly_paise or 0)
            )
            hra_monthly = paise_to_rupees(
                int(comp.hra_monthly_paise or 0)
            )
            special_monthly = paise_to_rupees(
                int(comp.special_allowance_monthly_paise or 0)
            )
            conveyance_monthly = (
                as_decimal(
                    getattr(sal_struct, "conveyance_monthly", 0) or 0
                )
                if sal_struct
                else Decimal("0.00")
            )

        elif sal_struct is not None:
            if str(sal_struct.currency or "INR").upper() != "INR":
                raise ValueError("Non-INR salary requires currency reconciliation.")
            basic_monthly = as_decimal(
                sal_struct.basic_monthly or 0
            )
            hra_monthly = as_decimal(
                sal_struct.hra_monthly or 0
            )
            conveyance_monthly = as_decimal(
                getattr(sal_struct, "conveyance_monthly", 0) or 0
            )
            special_monthly = as_decimal(
                sal_struct.special_allowance_monthly or 0
            )

        else:
            raise ValueError(
                "No applicable compensation or salary structure "
                "found for the employee's last working date."
            )

        allowances = (sal_struct.other_allowances or {}) if sal_struct else {}
        detected_da = Decimal("0.00")
        other_allowances_total = Decimal("0.00")
        for key, value in allowances.items():
            normalized_key = str(key).strip().lower().replace(" ", "_")
            raw_val = value.get("monthly", value.get("amount", 0)) if isinstance(value, dict) else value
            if normalized_key in {"da", "dearness_allowance"}:
                detected_da += as_decimal(raw_val or 0)
            else:
                other_allowances_total += as_decimal(raw_val or 0)
        da = as_decimal(da_monthly) if da_monthly is not None else detected_da
        gross_monthly = (
            basic_monthly + hra_monthly + conveyance_monthly + special_monthly + other_allowances_total + da
        ).quantize(Decimal("0.01"))


        # Resolve an active statutory configuration applicable
        # to the settlement calculation date.
        cfg: Optional[StatutoryComplianceConfig] = (
            await self.db.execute(
                select(StatutoryComplianceConfig)
                .where(
                    StatutoryComplianceConfig.company_id == company_id,
                    StatutoryComplianceConfig.is_active.is_(True),
                    StatutoryComplianceConfig.effective_from
                    <= last_working_date,
                )
                .order_by(
                    StatutoryComplianceConfig.effective_from.desc()
                )
            )
        ).scalars().first()

        if cfg is None:
            raise ValueError(
                "Applicable statutory configuration not found. "
                "Payroll configuration must be verified before FnF."
            )

        effective_cfg = cfg
        if any(bool(getattr(cfg, name, False)) for name in (
            "needs_ca_validation_pf_rates", "needs_ca_validation_esi_rates",
            "needs_ca_validation_pt_slabs", "needs_ca_validation_tds_slabs",
            "needs_ca_validation_gratuity", "needs_ca_validation_labour_codes",
        )):
            blockers.add("STATUTORY_CONFIGURATION_REQUIRES_VALIDATION")

        fixed_term_pro_rata = bool(
            getattr(
                effective_cfg,
                "fixed_term_pro_rata_gratuity_enabled",
                True,
            )
        )


        # 2. Gratuity: distinguish eligibility evidence from payment authority.
        from app.models.labour_codes_config import LabourCodesConfig
        from app.services.payroll.fnf_gratuity_values import add_months, gratuity_review, service_years
        policy_cap = None
        if await _table_available(self.db, "labour_codes_configs"):
            policy = (await self.db.scalars(select(LabourCodesConfig).where(
                LabourCodesConfig.company_id == company_id,
                LabourCodesConfig.is_active.is_(True),
                LabourCodesConfig.effective_from <= last_working_date,
            ).order_by(LabourCodesConfig.effective_from.desc(), LabourCodesConfig.id).limit(1))).first()
            if policy is not None:
                policy_cap = policy.gratuity_max_limit

        worked_days_in_final_year: Optional[int] = None
        attendance_evidence_status: Optional[str] = None
        if emp.joining_date is not None and last_working_date > emp.joining_date:
            raw_years, _ = service_years(emp.joining_date, last_working_date)
            if raw_years == 4:
                anniv_4 = add_months(emp.joining_date, 48) or emp.joining_date
                cal_days_in_5th = (last_working_date - anniv_4).days + 1
                att_present_dates: set[date] = set()
                att_total_rows = 0
                pai_rows_count = 0
                pai_paid_days_sum = Decimal("0")
                paid_leave_dates: set[date] = set()

                if await _table_available(self.db, "attendances"):
                    from app.attendance.models.attendance import Attendance
                    att_rows = (
                        await self.db.execute(
                            select(Attendance.date, Attendance.status).where(
                                Attendance.employee_id == emp.id,
                                Attendance.date >= anniv_4,
                                Attendance.date <= last_working_date,
                            )
                        )
                    ).all()
                    att_total_rows = len(att_rows)
                    for a_dt, a_status in att_rows:
                        st_norm = str(a_status or "").strip().lower()
                        if st_norm not in {"absent", "lop", "unpaid", "loss of pay"}:
                            att_present_dates.add(a_dt)

                if await _table_available(self.db, "leave_requests"):
                    from app.models.leave import LeaveRequest
                    lr_rows = (
                        await self.db.execute(
                            select(LeaveRequest.start_date, LeaveRequest.end_date, LeaveRequest.leave_type).where(
                                LeaveRequest.employee_id == emp.id,
                                LeaveRequest.status == "APPROVED",
                                LeaveRequest.start_date <= last_working_date,
                                LeaveRequest.end_date >= anniv_4,
                            )
                        )
                    ).all()
                    for l_start, l_end, l_type in lr_rows:
                        if not _is_unpaid_leave_type(l_type):
                            cur_d = max(anniv_4, l_start)
                            end_d = min(last_working_date, l_end)
                            while cur_d <= end_d:
                                if cur_d not in att_present_dates:
                                    paid_leave_dates.add(cur_d)
                                cur_d = date.fromordinal(cur_d.toordinal() + 1)

                if await _table_available(self.db, "payroll_attendance_inputs"):
                    ym_pairs: list[tuple[int, int]] = []
                    ym_cur = date(anniv_4.year, anniv_4.month, 1)
                    ym_end = date(last_working_date.year, last_working_date.month, 1)
                    while ym_cur <= ym_end:
                        ym_pairs.append((ym_cur.month, ym_cur.year))
                        ym_cur = date(ym_cur.year + (1 if ym_cur.month == 12 else 0), 1 if ym_cur.month == 12 else ym_cur.month + 1, 1)
                    if ym_pairs:
                        pai_rows = (
                            await self.db.execute(
                                select(PayrollAttendanceInput.paid_days).where(
                                    PayrollAttendanceInput.employee_id == emp.id,
                                    or_(*[
                                        (PayrollAttendanceInput.period_month == m) & (PayrollAttendanceInput.period_year == y)
                                        for m, y in ym_pairs
                                    ]),
                                )
                            )
                        ).scalars().all()
                        pai_rows_count = len(pai_rows)
                        for pd_val in pai_rows:
                            pai_paid_days_sum += as_decimal(pd_val or 0)

                if att_total_rows == 0 and pai_rows_count == 0 and not paid_leave_dates:
                    attendance_evidence_status = "MISSING"
                    worked_days_in_final_year = None
                else:
                    if att_total_rows > 0 or paid_leave_dates:
                        worked_days_in_final_year = min(
                            cal_days_in_5th,
                            len(att_present_dates) + len(paid_leave_dates),
                        )
                    else:
                        worked_days_in_final_year = min(
                            cal_days_in_5th,
                            int(pai_paid_days_sum.quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
                        )
                    expected_months = max(1, (cal_days_in_5th + 29) // 30)
                    if (
                        worked_days_in_final_year >= 190
                        or pai_rows_count >= expected_months
                        or att_total_rows >= 100
                    ):
                        attendance_evidence_status = "VERIFIED"
                    else:
                        attendance_evidence_status = "PARTIAL"

        # Only a linked exit supplies the event from the employee exit ledger.
        # Standalone previews cannot assert death/disablement or contract expiry.
        gratuity_validation = gratuity_review(basic_monthly, da, emp.joining_date, last_working_date,
            employment_type=emp.employment_type,
            exit_type=exit_obj.exit_type if exit_obj is not None else None,
            policy_cap=policy_cap, fixed_term_pro_rata=fixed_term_pro_rata,
            worked_days_in_final_year=worked_days_in_final_year,
            attendance_evidence_status=attendance_evidence_status)
        gratuity_paise = gratuity_validation["amount_paise"]
        gratuity = paise_to_rupees(gratuity_paise)
        if (gratuity_paise or self.is_fixed_term(emp.employment_type)
                or str(emp.employment_type or '').strip().upper() == 'CONTRACT'
                or gratuity_validation["eligible_estimate"] is None
                or (exit_obj is not None and str(exit_obj.exit_type).lower() in {"death","disablement","disability"})):
            blockers.add("GRATUITY_ENTITLEMENT_AND_TAX_REVIEW_REQUIRED")
            blockers.update(gratuity_validation["reason_codes"])
        if gratuity_validation["ex_gratia_review_required"]:
            blockers.add("GRATUITY_ENHANCED_BENEFIT_REVIEW_REQUIRED")

        # 3. Leave Encashment
        leave_breakup: list[dict] = []
        fy_start = last_working_date.year if last_working_date.month >= 4 else last_working_date.year - 1
        if await _table_available(self.db, "leave_balances"):
            from app.models.leave_balance import LeaveBalance


            balances = (
                await self.db.execute(
                    select(LeaveBalance).where(
                        LeaveBalance.employee_id == emp.id,
                        or_(
                            LeaveBalance.year.is_(None),
                            LeaveBalance.year == fy_start,
                        ),
                    )
                )
            ).scalars().all()

            seen_leave_types = set()

            for balance in balances:
                if balance.company_id != company_id:
                    raise ValueError("Leave balance organization mismatch; reconcile the ledger before FnF.")
                leave_key = (
                    balance.leave_type or ""
                ).strip().upper()

                if not leave_key:
                    raise ValueError("Invalid leave balance type.")

                if leave_key in seen_leave_types:
                    raise ValueError(
                        f"Multiple leave balances found for {leave_key}. "
                        "Reconcile balances before FnF calculation."
                    )

                seen_leave_types.add(leave_key)

        else:
            balances = []

        if balances:
            for balance in balances:
                leave_name = balance.leave_type or ""
                inferred = (
                    any(token in leave_name.lower() for token in ("earned", "privilege"))
                    or leave_name.strip().lower() == "el"
                )
                if balance.encashable is False or (balance.encashable is None and not inferred):
                    continue
                evidence = leave_evidence(balance)
                days = Decimal(evidence["candidate_days"])
                if balance.encashable is None or balance.year is None:
                    blockers.add("LEAVE_ENTITLEMENT_OR_YEAR_REQUIRES_REVIEW")
                basis = (leave_basis or balance.encashment_base or "BASIC").upper()
                divisor = leave_divisor or balance.encashment_divisor or 30
                amount = self.compute_leave_encashment(days, basic_monthly, basis, gross_monthly, divisor)
                if days > 0:
                    record_source("leave_balance", balance, rupees_to_paise(amount), balance.year,
                                  evidence=dict(evidence, basis=basis, divisor=divisor))
                    leave_breakup.append(
                        {"leave_type": leave_name, "days": days, "basis": basis, "divisor": divisor, "amount": amount}
                    )

        elif await _table_available(self.db, "employee_leave_policies"):
            leave_policies = (
                await self.db.execute(
                    select(EmployeeLeavePolicy).where(
                        EmployeeLeavePolicy.employee_id == emp.id,
                        or_(
                            EmployeeLeavePolicy.effective_from.is_(None),
                            EmployeeLeavePolicy.effective_from
                            <= last_working_date,
                        ),
                        or_(
                            EmployeeLeavePolicy.effective_to.is_(None),
                            EmployeeLeavePolicy.effective_to
                            >= last_working_date,
                        ),
                    )
                )
            ).scalars().all()

            seen_policy_types = set()

            for policy in leave_policies:
                policy_key = (policy.leave_type or "").strip().upper()

                if policy_key in seen_policy_types:
                    raise ValueError(
                        f"Overlapping leave policies for {policy_key}. "
                        "Authorized reconciliation is required."
                    )

                seen_policy_types.add(policy_key)

            for policy in leave_policies:
                inferred = (
                    any(token in (policy.leave_type or "").lower() for token in ("earned", "privilege"))
                    or (policy.leave_type or "").strip().lower() == "el"
                )
                if policy.encashable is False or (policy.encashable is None and not inferred):
                    continue
                days = max(Decimal("0"), Decimal(str(policy.total_days or 0)) - Decimal(str(policy.used_days or 0)))
                if policy.encashable_days is not None:
                    days = min(days, Decimal(str(policy.encashable_days)))
                basis = (leave_basis or policy.encashment_base or "BASIC").upper()
                divisor = leave_divisor or policy.encashment_divisor or 30
                amount = self.compute_leave_encashment(days, basic_monthly, basis, gross_monthly, divisor)
                if days > 0:
                    blockers.add("LEAVE_POLICY_IS_NOT_CONSUMPTION_LEDGER")
                    record_source("leave_policy", policy, rupees_to_paise(amount), fy_start)
                    leave_breakup.append(
                        {"leave_type": policy.leave_type, "days": days, "basis": basis, "divisor": divisor, "amount": amount}
                    )
        unused_leave_days = sum((item["days"] for item in leave_breakup), Decimal("0.00"))
        leave_encashment_paise = sum((rupees_to_paise(item["amount"]) for item in leave_breakup))
        leave_encashment = paise_to_rupees(leave_encashment_paise)
        if leave_encashment_paise:
            blockers.add("LEAVE_CONSUMPTION_AND_TAX_RECONCILIATION_REQUIRED")

        # 4. Notice Period Recovery / Compensation

        if required_notice_days is not None:
            req_notice = required_notice_days
        elif (
            exit_obj is not None
            and exit_obj.notice_period_days_required is not None
        ):
            req_notice = exit_obj.notice_period_days_required
        else:
            employee_notice = getattr(emp, "notice_period_days", None)
            req_notice = (
                employee_notice
                if employee_notice is not None
                else 30
            )

        act_notice = (
            served_notice_days
            if served_notice_days is not None
            else (exit_obj.notice_period_days_served if exit_obj else None)
        )
        resig_ref = (
            resignation_date
            or (exit_obj.created_at.date() if exit_obj and getattr(exit_obj, "created_at", None) else None)
            or last_working_date
        )
        if act_notice is None:
            if exit_obj is not None and await _table_available(self.db, "attendances"):
                from app.attendance.models.attendance import Attendance as EmployeeAttendance
                from app.attendance.models.attendance import AttendanceState
                from sqlalchemy import and_

                att_cnt = await self.db.scalar(
                    select(func.count(EmployeeAttendance.id)).where(
                        and_(
                            EmployeeAttendance.employee_id == emp.id,
                            EmployeeAttendance.company_id == company_id,
                            EmployeeAttendance.date >= resig_ref,
                            EmployeeAttendance.date <= last_working_date,
                            EmployeeAttendance.attendance_state.in_(
                                [
                                    AttendanceState.CHECKED_OUT,
                                    AttendanceState.AUTO_CHECKED_OUT,
                                    AttendanceState.CORRECTED,
                                ]
                            ),
                        )
                    )
                )
                act_notice = int(att_cnt or 0)

            if act_notice is None:
                act_notice = max(
                    0, (last_working_date - resig_ref).days
                )

        if req_notice < 0 or act_notice < 0:
            raise ValueError("Notice period days cannot be negative.")

        if resig_ref > last_working_date:
            raise ValueError(
                "Notice start date cannot be after last working date."
            )


        waived = (exit_obj.notice_waived if exit_obj else False) if notice_waived is None else notice_waived
        buyout = (exit_obj.notice_buyout if exit_obj else False) if notice_buyout is None else notice_buyout
        notice_recovery, notice_payout = self.compute_notice_recovery(
            required_notice_days=req_notice,
            actual_notice_days=int(act_notice),
            basic_monthly=basic_monthly,
            waived=bool(waived),
            buyout=bool(buyout),
        )
        notice_recovery_paise = rupees_to_paise(notice_recovery)
        notice_payout_paise = rupees_to_paise(notice_payout)
        shortfall_days = max(0, req_notice - int(act_notice))
        if notice_recovery_paise or notice_payout_paise:
            blockers.add("NOTICE_POLICY_AND_PAYMENT_RECONCILIATION_REQUIRED")
        if waived or buyout:
            blockers.add("NOTICE_WAIVER_OR_BUYOUT_REQUIRES_REVIEW")

        # 5. Outstanding Loans & Salary Advances (split cleanly)
        loan_recovery_paise = 0
        advance_recovery_paise = 0
        if await _table_available(self.db, "advance_loans"):
            loans = (
                await self.db.execute(
                    select(AdvanceLoan).where(
                        AdvanceLoan.employee_id == emp.id,
                        AdvanceLoan.company_id == company_id, AdvanceLoan.status == "ACTIVE"
                    )
                )
            ).scalars().all()
            installments_by_loan = {}
            history_available = await _table_available(self.db, "advance_loan_installments") if loans else True
            if loans and history_available:
                rows = (await self.db.execute(select(AdvanceLoanInstallment).where(
                    AdvanceLoanInstallment.loan_id.in_([loan.id for loan in loans])
                ))).scalars().all()
                for installment in rows:
                    installments_by_loan.setdefault(installment.loan_id, []).append(installment)
            for loan in loans:
                evidence = loan_evidence(loan, installments_by_loan.get(loan.id, []), history_available=history_available)
                bal_paise = evidence["outstanding_paise"]
                if evidence["issues"]:
                    blockers.add("LOAN_HISTORY_REQUIRES_RECONCILIATION")
                    withhold_source("advance_loan", loan, "LOAN_HISTORY_REQUIRES_RECONCILIATION",
                                    amount_paise=bal_paise, evidence=evidence)
                    continue
                if not bal_paise:
                    continue
                record_source("advance_loan", loan, bal_paise, evidence=evidence)
                blockers.add("LOAN_CONSUMPTION_RECONCILIATION_REQUIRED")
                if str(loan.loan_type).upper() == "ADVANCE":
                    advance_recovery_paise += bal_paise
                else:
                    loan_recovery_paise += bal_paise
        total_loan_adv_paise = loan_recovery_paise + advance_recovery_paise

        # 6. Pending & Prorated Salary (zero duplication with regular payroll!)
        exit_month_start = date(last_working_date.year, last_working_date.month, 1)
        exit_month_days = calendar.monthrange(last_working_date.year, last_working_date.month)[1]

        # Check regular Payslips already covering exit month
        exit_month_slips = list(
            (
                await self.db.execute(
                    select(Payslip, PayrollRun)
                    .outerjoin(PayrollRun, Payslip.payroll_run_id == PayrollRun.id)
                    .where(
                        Payslip.employee_id == emp.id,
                        Payslip.company_id == company_id,
                        Payslip.period_month == last_working_date.month,
                        Payslip.period_year == last_working_date.year,
                    )
                )
            ).all()
        )
        # A processed but unpaid run owns a possible salary liability too.
        # Persisted cancelled/void postings are not proof of an audited reversal.
        from app.services.payroll.salary_ownership_service import SalaryOwnershipService
        regular_payroll_owns_exit_month = bool(exit_month_slips) or await SalaryOwnershipService.regular_posting_exists(
            self.db, company_id=company_id, employee_id=emp.id, month=last_working_date,
        )

        already_paid_exit_month = any(
            str(ps.payment_status or "").upper() == "PAID"
            and (pr is None or str(pr.status or "").upper() not in {"CANCELLED", "VOID", "REJECTED"})
            for ps, pr in exit_month_slips
        )
        # A regular payroll can own a salary liability without having paid it.
        # Keep preview amounts distinct; the unresolved liability must be reconciled before finalization.
        if regular_payroll_owns_exit_month:
            blockers.add("EXIT_MONTH_PAYROLL_OWNERSHIP_REQUIRES_RECONCILIATION")
        # Unpaid finalized/processed prior-month runs strictly before exit month
        pending_salary_paise = 0
        if unpaid_salary is not None:
            pending_salary_paise = rupees_to_paise(unpaid_salary)
        elif exit_obj is not None and getattr(exit_obj, "unpaid_salary_days", None) is not None:
            unpaid_days = max(Decimal("0"), as_decimal(exit_obj.unpaid_salary_days))
            pending_salary_paise = round_paise(
                Decimal(rupees_to_paise(basic_monthly)) / Decimal("26") * unpaid_days
            )
        elif await _table_available(self.db, "payroll_run_employees"):
            unpaid_rows = (
                await self.db.execute(
                    select(PayrollRunEmployee)
                    .join(PayrollRun, PayrollRunEmployee.run_id == PayrollRun.id)
                    .join(PayrollPeriod, PayrollRun.period_id == PayrollPeriod.id)
                    .where(
                        PayrollRunEmployee.employee_id == emp.id,
                        PayrollRunEmployee.company_id == company_id,
                        PayrollRun.company_id == company_id,
                        PayrollPeriod.company_id == company_id,
                        PayrollPeriod.end_date < exit_month_start,
                        PayrollRun.status.in_(("PROCESSED", "UNDER_REVIEW", "APPROVED", "FINALIZED", "LOCKED")),
                        PayrollRunEmployee.status.in_(("PENDING", "PROCESSED", "FINALIZED")),
                    )
                )
            ).scalars().all()
            # These are net liabilities, not new gross salary. Keep them out of
            # taxable earnings and require reconciliation through their owning payroll.
            for row in unpaid_rows:
                record_source("prior_payroll_liability", row, int(row.net_pay_paise or 0))
            if unpaid_rows:
                blockers.add("PRIOR_PAYROLL_LIABILITY_REQUIRES_RECONCILIATION")

        # Prorated salary for exit month worked days (only if regular payroll did NOT already pay/finalize it!)
        prorated_salary_paise = 0
        if not regular_payroll_owns_exit_month and unpaid_salary is None:
            eff_start = max(exit_month_start, emp.joining_date) if emp.joining_date else exit_month_start
            if last_working_date >= eff_start:
                worked_days = Decimal((last_working_date - eff_start).days + 1)
                gross_month_paise = rupees_to_paise(gross_monthly)
                prorated_salary_paise = round_paise(
                    Decimal(gross_month_paise) * worked_days / Decimal(exit_month_days)
                )

        if pending_salary_paise or prorated_salary_paise:
            blockers.add("SALARY_SHARED_RESERVATION_AND_PRORATION_REQUIRED")

        # 7. Approved Arrears, Bonus, Incentives, Reimbursements & Variable Deductions
        attendance_row = None
        if await _table_available(self.db, "payroll_attendance_inputs"):
            attendance_row = (
                await self.db.execute(
                    select(PayrollAttendanceInput).where(
                        PayrollAttendanceInput.employee_id == emp.id,
                        PayrollAttendanceInput.company_id == company_id,
                        PayrollAttendanceInput.period_month == last_working_date.month,
                        PayrollAttendanceInput.period_year == last_working_date.year,
                    )
                )
            ).scalar_one_or_none()

        if attendance_row is not None:
            record_source("payroll_attendance_input", attendance_row, 0, f"{last_working_date:%Y-%m}")
            blockers.add("ATTENDANCE_INPUT_RECONCILIATION_REQUIRED")

        ledger_arrears_paise = 0
        ledger_arrear_recovery_paise = 0

        if await _table_available(self.db, "arrear_ledgers"):
            pending_arrears = (
                await self.db.execute(
                    select(ArrearLedger).where(
                        ArrearLedger.employee_id == emp.id,
                        ArrearLedger.company_id == company_id,
                        ArrearLedger.status == "PENDING",
                    )
                )
            ).scalars().all()

            holds, issues = await self._preview_source_holds(
                employee=emp, source_type="ARREAR", business_rows=pending_arrears,
            )
            blockers.update(issues)
            for row in pending_arrears:
                if row.id in holds:
                    withhold_source("arrear_ledger", row, holds[row.id])
                    continue
                amount = int(row.amount_paise or 0)
                if not amount:
                    continue
                record_source("arrear_ledger", row, amount, row.target_period_id)
                if amount > 0:
                    ledger_arrears_paise += amount
                else:
                    ledger_arrear_recovery_paise += -amount
                blockers.add("ARREAR_SHARED_RESERVATION_REQUIRED")

        alias_types = set()
        if await _table_available(self.db, "variable_inputs"):
            alias_types = {str(value or "").lower() for value in (await self.db.execute(
                select(VariableInput.type).where(
                    VariableInput.employee_id == emp.id, VariableInput.company_id == company_id,
                    VariableInput.amount_paise != 0,
                    or_(VariableInput.is_locked.is_(True),
                        VariableInput.status.notin_(("REJECTED", "CANCELLED", "DRAFT"))),
                ).distinct()
            )).scalars().all()}
        direct_bonus_present = False
        direct_reimbursement_present = False
        direct_loan_present = bool(loan_recovery_paise or advance_recovery_paise or any(
            x["type"] == "advance_loan" for x in withheld_sources))
        reimbursements_paise = 0
        if await _table_available(self.db, "reimbursement_claims"):
            reimb_rows = (
                await self.db.execute(
                    select(ReimbursementClaim).where(
                        ReimbursementClaim.employee_id == emp.id,
                        ReimbursementClaim.company_id == company_id,
                        ReimbursementClaim.deleted_at.is_(None),
                        ReimbursementClaim.claim_date <= last_working_date,
                        ReimbursementClaim.status.in_(("APPROVED", "QUEUED", "PAYROLL_APPROVED", "PAID")),
                    )
                )
            ).scalars().all()
            direct_reimbursement_present = any(row.amount != 0 for row in reimb_rows)
            for row in reimb_rows:
                if row.status == "PAID":
                    continue  # status is not bank proof; never treat a paid claim as a new entitlement
                if str(row.currency or "").upper() != "INR":
                    raise ValueError("Non-INR or unspecified reimbursement currency requires reconciliation.")
                amount = exact_paise(row.amount, "reimbursement")
                if amount:
                    reason = award_hold(row, aliases_present=bool(alias_types & REIMBURSEMENT_TYPES), reimbursement=True)
                    if reason:
                        withhold_source("reimbursement_claim", row, reason, amount_paise=amount)
                        blockers.add("REIMBURSEMENT_OWNERSHIP_REQUIRES_REVIEW")
                        continue
                    reimbursements_paise += amount
                    record_source("reimbursement_claim", row, amount, row.claim_date,
                                  evidence={"approved_by": str(row.approved_by), "approved_at": str(row.approved_at),
                                            "payout_mode": str(row.payout_mode), "currency": str(row.currency)})
                    blockers.add("REIMBURSEMENT_SHARED_RESERVATION_REQUIRED")

        approved_bonus_award_paise = 0
        if await _table_available(self.db, "bonus_awards"):
            award_rows = (
                await self.db.execute(
                    select(BonusAward).where(
                        BonusAward.employee_id == emp.id,
                        BonusAward.company_id == company_id,
                        BonusAward.status.in_(("APPROVED", "QUEUED", "PAID")),
                    )
                )
            ).scalars().all()
            direct_bonus_present = any(row.amount != 0 for row in award_rows)
            for row in award_rows:
                if row.status == "PAID":
                    continue
                amount = exact_paise(row.amount, "bonus award")
                if amount:
                    reason = award_hold(row, aliases_present=bool(alias_types & BONUS_TYPES) or bool(attendance_row and attendance_row.one_time_bonus))
                    if reason:
                        withhold_source("bonus_award", row, reason, amount_paise=amount)
                        blockers.add("BONUS_OWNERSHIP_REQUIRES_REVIEW")
                        continue
                    approved_bonus_award_paise += amount
                    record_source("bonus_award", row, amount, row.pay_cycle_id,
                                  evidence={"approved_by": str(row.approved_by), "approved_at": str(row.approved_at),
                                            "bonus_plan_id": str(row.bonus_plan_id) if row.bonus_plan_id else None})
                    blockers.add("BONUS_SHARED_RESERVATION_REQUIRED")

        var_bonus_paise = 0
        var_incentive_paise = 0
        var_overtime_paise = 0
        var_reimb_paise = 0
        var_asset_ded_paise = 0
        var_other_ded_paise = 0
        if await _table_available(self.db, "variable_inputs"):
            vis = (
                await self.db.execute(
                    select(VariableInput).where(
                        VariableInput.employee_id == emp.id,
                        VariableInput.company_id == company_id,
                        VariableInput.status == "APPROVED",
                        VariableInput.is_locked == False,  # noqa: E712
                    )
                )
            ).scalars().all()
            holds, issues = await self._preview_source_holds(
                employee=emp, source_type="VARIABLE_INPUT", business_rows=vis,
            )
            blockers.update(issues)
            for v in vis:
                if v.id in holds:
                    withhold_source("variable_input", v, holds[v.id])
                    continue
                vt = str(v.type or "").lower()
                amt = int(v.amount_paise or 0)
                if amt <= 0:
                    if amt < 0:
                        blockers.add("SIGNED_VARIABLE_INPUT_REQUIRES_RECONCILIATION")
                    continue
                if vt not in {"bonus", "one_time_bonus", "statutory_bonus", "incentive", "commission", "overtime", "reimbursement", "asset_recovery", "deduction", "recovery", "advance_recovery", "loan_recovery", "fine"}:
                    blockers.add("UNMAPPED_VARIABLE_INPUT_REQUIRES_RECONCILIATION")
                    continue
                if ((direct_bonus_present and vt in BONUS_TYPES)
                        or (direct_reimbursement_present and vt in REIMBURSEMENT_TYPES)
                        or (direct_loan_present and vt in LOAN_TYPES)):
                    withhold_source("variable_input", v, "DERIVED_SOURCE_PROVENANCE_REQUIRED")
                    blockers.add("DERIVED_SOURCE_PROVENANCE_REQUIRED")
                    continue
                record_source("variable_input", v, amt, v.period_id)
                blockers.add("VARIABLE_INPUT_SHARED_RESERVATION_REQUIRED")
                if vt in {"bonus", "one_time_bonus", "statutory_bonus"}:
                    var_bonus_paise += amt
                elif vt in {"incentive", "commission"}:
                    var_incentive_paise += amt
                elif vt in {"overtime"}:
                    var_overtime_paise += amt
                elif vt in {"reimbursement"}:
                    var_reimb_paise += amt
                elif vt in {"asset_recovery"}:
                    var_asset_ded_paise += amt
                elif vt in {"deduction", "recovery", "advance_recovery", "loan_recovery", "fine"}:
                    var_other_ded_paise += amt

        arrears_paise = (
            rupees_to_paise(attendance_row.arrears if attendance_row else 0)
            + rupees_to_paise(arrears or 0)
            + ledger_arrears_paise
            + var_overtime_paise
        )
        reimbursements_paise += var_reimb_paise

        # Contractual annual bonus is not itself an approved payable award.
        attendance_bonus_paise = rupees_to_paise(attendance_row.one_time_bonus if attendance_row else 0)
        if direct_bonus_present and attendance_bonus_paise:
            withhold_source("payroll_attendance_bonus", attendance_row, "DERIVED_SOURCE_PROVENANCE_REQUIRED",
                            amount_paise=attendance_bonus_paise)
            blockers.add("DERIVED_SOURCE_PROVENANCE_REQUIRED")
            attendance_bonus_paise = 0
        bonus_paise = (
            attendance_bonus_paise
            + rupees_to_paise(variable_bonus or 0)
            + approved_bonus_award_paise
            + var_bonus_paise
        )

        incentives_paise = var_incentive_paise

        # 8. Asset recovery deductions (unreturned / damaged exit assets + override/variable)
        asset_recovery_paise = rupees_to_paise(asset_recovery_override or 0) + var_asset_ded_paise
        if exit_obj is not None and await _table_available(self.db, "asset_returns"):
            bad_assets = (
                await self.db.execute(
                    select(AssetReturn).where(
                        AssetReturn.exit_id == exit_obj.id,
                        or_(AssetReturn.return_status.is_(None), func.upper(AssetReturn.return_status) != "RETURNED"),
                    )
                )
            ).scalars().all()
            for a_ret in bad_assets:
                record_source("asset_return", a_ret, 0, evidence={"return_status": str(a_ret.return_status),
                              "return_date": str(a_ret.return_date) if a_ret.return_date else None})
                blockers.add("ASSET_RECOVERY_REQUIRES_AUTHORIZED_AMOUNT")

        other_deductions_paise = rupees_to_paise(other_deductions_override or 0) + var_other_ded_paise + ledger_arrear_recovery_paise

        # 9. Statutory deductions on taxable settlement salary/earnings (PF, ESI, PT, TDS)
        taxable_salary_part_paise = pending_salary_paise + prorated_salary_paise + arrears_paise + bonus_paise + incentives_paise
        statutory_pf_paise = 0
        statutory_esi_paise = 0
        statutory_pt_paise = 0
        tds_paise = 0

        if not regular_payroll_owns_exit_month and taxable_salary_part_paise > 0:
            # Prorated basic wage share for PF calculation
            eff_start = max(exit_month_start, emp.joining_date) if emp.joining_date else exit_month_start
            worked_ratio = (
                Decimal((last_working_date - eff_start).days + 1) / Decimal(exit_month_days)
                if last_working_date >= eff_start
                else Decimal("0")
            )
            prorated_basic_paise = round_paise(Decimal(rupees_to_paise(basic_monthly)) * worked_ratio) if prorated_salary_paise > 0 else 0
            prorated_da_paise = round_paise(Decimal(rupees_to_paise(da)) * worked_ratio) if prorated_salary_paise > 0 else 0
            if prorated_basic_paise + prorated_da_paise > 0 and bool(getattr(effective_cfg, "pf_enabled", True)):
                pf_res = StatutoryService.calculate_pf(
                    basic_paise=prorated_basic_paise,
                    da_paise=prorated_da_paise,
                    vpf_rate=getattr(emp, "vpf_rate", 0),
                    config=effective_cfg,
                    is_pf_eligible=bool(getattr(emp, "is_pf_eligible", True)),
                    pf_membership_active=bool(getattr(emp, "pf_membership_active", True)),
                    is_international_worker=bool(getattr(emp, "is_international_worker", False)),
                    pf_wage_ceiling_applicable=bool(getattr(emp, "pf_wage_ceiling_applicable", True)),
                    pf_higher_wage_opted=bool(getattr(emp, "pf_higher_wage_opted", False)),
                    as_of_date=last_working_date,
                )
                statutory_pf_paise = pf_res["employee_pf_paise"]

            esi_res = StatutoryService.calculate_esi(
                gross_monthly_paise=prorated_salary_paise,
                config=effective_cfg,
                contribution_wage_paise=prorated_salary_paise,
                coverage_wage_paise=rupees_to_paise(gross_monthly),
                is_pwd=bool(getattr(emp, "is_pwd", False)),
                covered_at_period_start=bool(getattr(emp, "esi_covered_at_period_start", False)),
                as_of_date=last_working_date,
            )
            statutory_esi_paise = esi_res["employee_esi_paise"]

            if prorated_salary_paise > 0 and getattr(effective_cfg, "pt_state", None):
                emp_state = StatutoryService._state_code(
                    getattr(emp, "state", None) or getattr(emp, "work_location", None) or effective_cfg.pt_state
                )
                pt_res = StatutoryService.calculate_pt(
                    gross_monthly_paise=prorated_salary_paise,
                    state=emp_state,
                    month=last_working_date.month,
                    gender=getattr(emp, "gender", "MALE") or "MALE",
                    effective_date=last_working_date,
                )
                statutory_pt_paise = pt_res["pt_paise"]

            # TDS on exit-FY salary + taxable FnF payouts (Gratuity <= ₹20L & eligible leave encashment exempt)
            fy_label = StatutoryService.financial_year_for_salary_payment(last_working_date)
            fy_date_start = date(fy_start, 4, 1)
            ytd_gross_paise = 0
            ytd_tds_paise = 0
            if await _table_available(self.db, "payslips"):
                fy_end = date(fy_start + 1, 4, 1)
                ytd_row = (
                    await self.db.execute(
                        select(
                            func.coalesce(func.sum(Payslip.gross_earnings), 0),
                            func.coalesce(func.sum(Payslip.tds), 0),
                        ).where(
                            Payslip.employee_id == emp.id,
                            Payslip.company_id == company_id,
                            Payslip.payment_status == "PAID",
                            Payslip.payment_date >= fy_date_start,
                            Payslip.payment_date < fy_end,
                            Payslip.payment_date <= last_working_date,
                        )
                    )
                ).one()
                ytd_gross_paise = rupees_to_paise(ytd_row[0] or 0)
                ytd_tds_paise = rupees_to_paise(ytd_row[1] or 0)

            decl = None
            if await _table_available(self.db, "employee_investment_declarations"):
                decl = (
                    await self.db.execute(
                        select(EmployeeInvestmentDeclaration).where(
                            EmployeeInvestmentDeclaration.employee_id == emp.id,
                            EmployeeInvestmentDeclaration.financial_year == fy_label,
                        )
                    )
                ).scalars().first()
                if decl is not None and decl.company_id is not None and decl.company_id != company_id:
                    # Never use a foreign tenant's declaration in the estimate.
                    blockers.add("TAX_DECLARATION_TENANT_MISMATCH")
                    decl = None
            tax_info = None
            if await _table_available(self.db, "employee_tax_info"):
                from app.models.employee_tax_info import EmployeeTaxInfo
                tax_info = (
                    await self.db.execute(
                        select(EmployeeTaxInfo).where(EmployeeTaxInfo.employee_id == emp.id)
                    )
                ).scalars().first()
            regime = resolve_tax_regime(
                declaration=decl,
                tax_info=tax_info,
                employee=emp,
                salary_structure=sal_struct,
                config=effective_cfg,
                financial_year=fy_label,
            ).regime
            taxable_gratuity_paise = int(gratuity_validation.get("taxable_gratuity_paise") or 0) if isinstance(gratuity_validation, dict) else 0
            annual_fy_income_paise = ytd_gross_paise + taxable_salary_part_paise + taxable_gratuity_paise
            tds_res = StatutoryService.calculate_tds(
                annual_gross_paise=annual_fy_income_paise,
                tax_regime=regime,
                financial_year=fy_label,
                current_month=last_working_date.month,
                remaining_months=1,
                ytd_tds_paise=ytd_tds_paise,
                residency_status=getattr(emp, "residency_status", "RESIDENT") or "RESIDENT",
                date_of_birth=getattr(emp, "date_of_birth", None),
                is_exit_month=True,
            )
            tds_paise = tds_res["current_month_tds_paise"]

        if taxable_salary_part_paise or gratuity_paise or leave_encashment_paise or notice_payout_paise or reimbursements_paise:
            blockers.add("FINAL_STATUTORY_AND_PAYMENT_DATE_RECONCILIATION_REQUIRED")

        gross_earnings_paise = (
            pending_salary_paise
            + prorated_salary_paise
            + arrears_paise
            + leave_encashment_paise
            + gratuity_paise
            + bonus_paise
            + incentives_paise
            + reimbursements_paise
            + notice_payout_paise
        )
        total_deductions_paise = (
            notice_recovery_paise
            + total_loan_adv_paise
            + asset_recovery_paise
            + statutory_pf_paise
            + statutory_esi_paise
            + statutory_pt_paise
            + tds_paise
            + other_deductions_paise
        )
        net_payable_paise = gross_earnings_paise - total_deductions_paise
        tenure_years = round((last_working_date - emp.joining_date).days / 365.25, 1) if emp.joining_date else 0.0

        # Registry holds are already excluded from candidate totals above.
        # The remaining preview is still provisional: historical ownership,
        # salary coverage, tax and all other financial sources are unresolved.

        statutory_review = None
        if await _table_available(self.db, "payslips") and await _table_available(self.db, "payroll_runs"):
            from app.services.payroll.statutory_history_review_service import review
            statutory_review = await review(self.db, company_id=company_id, employee_id=emp.id,
                joining_date=emp.joining_date, as_of=last_working_date, current={
                    "PF":statutory_pf_paise, "ESI":statutory_esi_paise, "PT":statutory_pt_paise,
                    "TDS":tds_paise, "GRATUITY":gratuity_paise, "BONUS":bonus_paise,
                    "LEAVE_ENCASHMENT":leave_encashment_paise})

        return {
            "exit_id": str(exit_id) if exit_id else None,
            "employee_id": str(emp.id),
            "employee_name": f"{emp.first_name or ''} {emp.last_name or ''}".strip(),
            "joining_date": emp.joining_date.isoformat() if emp.joining_date else None,
            "last_working_date": last_working_date.isoformat(),
            "tenure_years": tenure_years,
            "basic_monthly": float(basic_monthly),
            "da_monthly": float(da),
            "gross_monthly": float(gross_monthly),
            "last_salary": float(gross_monthly),
            "base_pending_salary": float(paise_to_rupees(pending_salary_paise)),
            "prorated_salary": float(paise_to_rupees(prorated_salary_paise)),
            "arrears": float(paise_to_rupees(arrears_paise)),
            "pending_salary": float(paise_to_rupees(pending_salary_paise + prorated_salary_paise + arrears_paise)),
            "leave_encashment": float(leave_encashment),
            "unused_leave_days": float(unused_leave_days),
            "leave_breakup": [
                {**item, "days": float(item["days"]), "amount": float(item["amount"])} for item in leave_breakup
            ],
            "gratuity": float(gratuity),
            "gratuity_ceiling": float(paise_to_rupees(gratuity_validation["statutory_cap_paise"])),
            "gratuity_validation": gratuity_validation,
            "statutory_history_review": statutory_review,
            "bonus": float(paise_to_rupees(bonus_paise)),
            "incentives": float(paise_to_rupees(incentives_paise + notice_payout_paise)),
            "reimbursements": float(paise_to_rupees(reimbursements_paise)),
            "recoveries": float(paise_to_rupees(total_deductions_paise)),
            "notice_recovery": float(notice_recovery),
            "notice_payout": float(notice_payout),
            "required_notice_days": req_notice,
            "actual_notice_days": int(act_notice),
            "notice_shortfall_days": shortfall_days,
            "notice_waived": bool(waived),
            "notice_buyout": bool(buyout),
            "asset_recovery": float(paise_to_rupees(asset_recovery_paise)),
            "loan_recovery": float(paise_to_rupees(total_loan_adv_paise)),
            "salary_advance_recovery": float(paise_to_rupees(advance_recovery_paise)),
            "statutory_pf": float(paise_to_rupees(statutory_pf_paise)),
            "statutory_esi": float(paise_to_rupees(statutory_esi_paise)),
            "professional_tax": float(paise_to_rupees(statutory_pt_paise)),
            "tds": float(paise_to_rupees(tds_paise)),
            "other_deductions": float(paise_to_rupees(other_deductions_paise)),
            "gross_settlement": float(paise_to_rupees(gross_earnings_paise)),
            "total_earnings": float(paise_to_rupees(gross_earnings_paise)),
            "total_deductions": float(paise_to_rupees(total_deductions_paise)),
            "net_payable_amount": float(paise_to_rupees(net_payable_paise)),
            "payment_status": "PENDING",
            # Exact minor-unit integer paise breakdown (source of truth)
            "pending_salary_paise": pending_salary_paise,
            "prorated_salary_paise": prorated_salary_paise,
            "arrears_paise": arrears_paise,
            "leave_encashment_paise": leave_encashment_paise,
            "gratuity_paise": gratuity_paise,
            "bonus_paise": bonus_paise,
            "incentives_paise": incentives_paise,
            "reimbursements_paise": reimbursements_paise,
            "notice_payout_paise": notice_payout_paise,
            "notice_recovery_paise": notice_recovery_paise,
            "loan_recovery_paise": loan_recovery_paise,
            "salary_advance_recovery_paise": advance_recovery_paise,
            "total_loan_recovery_paise": total_loan_adv_paise,
            "asset_recovery_paise": asset_recovery_paise,
            "statutory_pf_paise": statutory_pf_paise,
            "statutory_esi_paise": statutory_esi_paise,
            "professional_tax_paise": statutory_pt_paise,
            "tds_paise": tds_paise,
            "other_deductions_paise": other_deductions_paise,
            "gross_earnings_paise": gross_earnings_paise,
            "total_deductions_paise": total_deductions_paise,
            "net_payable_paise": net_payable_paise,
            "already_paid_exit_month": already_paid_exit_month,
            "regular_payroll_owns_exit_month": regular_payroll_owns_exit_month,
            "source_manifest_version": 1,
            "financial_sources": sorted(sources, key=lambda row: (row["type"], row["id"])),
            "withheld_financial_sources": sorted(withheld_sources, key=lambda row: (row["type"], row["id"])),
            "finalization_blockers": sorted(blockers),
            "calculation_is_provisional": bool(blockers),
        }

    async def calculate_fnf_preview(
        self,
        exit_id: uuid.UUID,
        *,
        leave_basis: str | None = None,
        leave_divisor: int | None = None,
        da_monthly: Decimal | None = None,
        notice_waived: bool | None = None,
        notice_buyout: bool | None = None,
        unpaid_salary: Decimal | None = None,
        arrears: Decimal | None = None,
        variable_bonus: Decimal | None = None,
    ) -> dict:
        """Calculate a complete, reproducible FnF breakup from real ledgers."""

        exit_obj = (
            await self.db.execute(
                select(EmployeeExit)
                .where(
                    EmployeeExit.id == exit_id,
                    EmployeeExit.is_deleted.is_(False),
                )
                .options(selectinload(EmployeeExit.employee))
            )
        ).scalar_one_or_none()

        if not exit_obj or not exit_obj.employee:
            raise ValueError("Exit request or employee not found.")

        if exit_obj.employee.is_deleted:
            raise ValueError("Employee has been deleted.")

        if (
            exit_obj.company_id is None
            or exit_obj.employee.company_id != exit_obj.company_id
        ):
            raise ValueError("Employee and exit company mismatch.")

        if exit_obj.status in {
            "CANCELLED",
            "MANAGER_REJECTED",
            "HR_REJECTED",
        }:
            raise ValueError(
                "FnF cannot be calculated for a cancelled or rejected exit."
            )

        return await self.calculate_settlement_for_employee(
            employee_id=exit_obj.employee.id,
            last_working_date=exit_obj.last_working_date,
            resignation_date=exit_obj.created_at.date() if getattr(exit_obj, "created_at", None) else None,
            exit_id=exit_id,
            exit_obj=exit_obj,
            leave_basis=leave_basis,
            leave_divisor=leave_divisor,
            da_monthly=da_monthly,
            notice_waived=notice_waived,
            notice_buyout=notice_buyout,
            unpaid_salary=unpaid_salary,
            arrears=arrears,
            variable_bonus=variable_bonus,
        )
