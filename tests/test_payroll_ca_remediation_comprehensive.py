"""Comprehensive verification suite for OFC360 FY 2026-27 CA Statutory Remediation (Tasks 01-10).

Covers both deterministic unit cases and real disposable PostgreSQL 18 workflows
for DISC-01, DISC-03, DISC-07, DISC-08, DISC-09, DISC-10, DISC-11, DISC-12,
ESI Rule 52 daily/piece/monthly wage-basis propagation, and RBAC/privacy controls.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from app.attendance.models.attendance import Attendance
from app.db.database import get_db_session
from app.main import create_app
from app.middleware.auth import get_current_user_claims
from app.models.company import Branch, Company, LegalEntity
from app.models.employee import Employee
from app.models.employee_bank_account import EmployeeBankAccount
from app.models.employee_tax_info import EmployeeTaxInfo
from app.models.exit import EmployeeExit
from app.models.leave import LeaveRequest
from app.models.payroll import (
    EmployeeInvestmentDeclaration,
    PayrollAuditLog,
    PayrollRun,
    Payslip,
    SalaryStructure,
    StatutoryComplianceConfig,
)
from app.models.payroll_compliance import StateStatutoryRule
from app.models.payroll_models import (
    Compensation,
    PayrollPeriod,
    PayrollRunEmployee,
    VariableInput,
)
from app.models.statutory_pf_profiles import EmployeeForm11Declaration
from app.schemas.payroll_v2.full_and_final import ExitDetails
from app.services.fnf_calculation_service import FnfCalculationService
from app.services.payroll.fnf_gratuity_values import gratuity_review, service_years
from app.services.payroll.full_and_final_service import FullAndFinalService
from app.services.payroll.lwf_catalog import ALL_INDIA_JURISDICTION_CODES
from app.services.payroll.run_service import PayrollRunService
from app.services.payroll.statutory_service import StatutoryService
from app.services.payroll.tax_regime_resolver import (
    normalize_tax_regime,
    require_tax_election_authorization,
    resolve_tax_regime,
)
from payroll_migrated_db import migrated_session, seed_payroll_actor


# =============================================================================
# TASK 01 (DISC-01): Karnataka LWF Threshold 50 -> 10 (Act No. 05 of 2026)
# =============================================================================


@pytest.mark.parametrize(
    ("headcount", "on_date", "expected_ee", "expected_er", "expected_reason"),
    [
        (0, date(2026, 12, 1), 0, 0, "ESTABLISHMENT_BELOW_10_EMPLOYEES"),
        (9, date(2026, 12, 1), 0, 0, "ESTABLISHMENT_BELOW_10_EMPLOYEES"),
        (10, date(2026, 12, 1), 5000, 10000, None),
        (11, date(2026, 12, 1), 5000, 10000, None),
        (35, date(2026, 12, 1), 5000, 10000, None),
        (49, date(2026, 12, 1), 5000, 10000, None),
        (50, date(2026, 12, 1), 5000, 10000, None),
        (51, date(2026, 12, 1), 5000, 10000, None),
        # Historical pre-2026-01-07 regime retains 50 threshold
        (49, date(2025, 12, 1), 0, 0, "ESTABLISHMENT_BELOW_50_EMPLOYEES"),
        (50, date(2025, 12, 1), 5000, 10000, None),
        (10, date(2025, 12, 1), 0, 0, "ESTABLISHMENT_BELOW_50_EMPLOYEES"),
        # Pre-2025 Act 05/2025 rate schedule retains Rs.20/Rs.40 with 50 threshold
        (50, date(2024, 12, 1), 2000, 4000, None),
    ],
)
def test_ka_lwf_effective_dated_threshold_and_rates(
    headcount, on_date, expected_ee, expected_er, expected_reason
):
    res = StatutoryService.calculate_lwf(
        2_500_000,
        state="KA",
        month=on_date.month,
        effective_date=on_date,
        establishment_employee_count=headcount,
    )
    assert (res["employee_lwf_paise"], res["employer_lwf_paise"], res["exempt_reason"]) == (
        expected_ee,
        expected_er,
        expected_reason,
    )


def test_ka_lwf_non_december_and_exempt_establishment():
    june = StatutoryService.calculate_lwf(
        2_500_000, state="KA", month=6, effective_date=date(2026, 6, 30), establishment_employee_count=35
    )
    assert (june["employee_lwf_paise"], june["employer_lwf_paise"]) == (0, 0)

    govt = StatutoryService.calculate_lwf(
        2_500_000,
        state="KA",
        month=12,
        effective_date=date(2026, 12, 31),
        establishment_type="GOVERNMENT",
        establishment_employee_count=35,
    )
    assert (govt["employee_lwf_paise"], govt["employer_lwf_paise"], govt["exempt_reason"]) == (
        0,
        0,
        "EXEMPT_ESTABLISHMENT_CATEGORY",
    )

    # Global 907a / catalog seed must respect the 10-employee post-2026-01-07 threshold
    global_seed = SimpleNamespace(
        company_id=None,
        effective_from=date(2020, 1, 1),
        lwf_employee_paise=2000,
        lwf_employer_paise=4000,
        lwf_frequency="ANNUAL",
        lwf_applicable_months=[12],
        rule_origin="LEGACY_2020_SEED",
        needs_ca_validation=True,
    )
    res_seed = StatutoryService.calculate_lwf(
        2_500_000,
        state="KA",
        month=12,
        rule=global_seed,
        effective_date=date(2026, 12, 31),
        establishment_employee_count=35,
    )
    assert (res_seed["employee_lwf_paise"], res_seed["employer_lwf_paise"], res_seed["used_corrected_seed"]) == (
        5000,
        10000,
        True,
    )


# =============================================================================
# TASK 03 (DISC-08): Centralized Tax Regime Precedence, RBAC, and Audit
# =============================================================================


def test_tax_regime_resolver_precedence_and_conflicts():
    # Declaration > EmployeeTaxInfo > Employee > SalaryStructure > Config > NEW
    res_emp = resolve_tax_regime(
        declaration=None,
        tax_info=None,
        employee=SimpleNamespace(tax_regime="OLD"),
        salary_structure=SimpleNamespace(tax_regime="NEW"),
        config=SimpleNamespace(default_tax_regime="NEW"),
        financial_year="2026-2027",
    )
    assert res_emp.regime == "OLD"
    assert res_emp.source == "EMPLOYEE_ELECTION"
    assert res_emp.conflict_detected is True

    # Rejected declaration falls back to EmployeeTaxInfo / Employee
    res_rej = resolve_tax_regime(
        declaration=SimpleNamespace(tax_regime="NEW", status="REJECTED", financial_year="2026-2027"),
        tax_info=SimpleNamespace(tax_regime="OLD"),
        employee=SimpleNamespace(tax_regime="NEW"),
        config=SimpleNamespace(default_tax_regime="NEW"),
        financial_year="2026-2027",
    )
    assert res_rej.regime == "OLD"
    assert res_rej.source == "EMPLOYEE_TAX_PROFILE"
    assert res_rej.conflict_detected is True

    # Foreign-FY declaration is ignored cleanly
    res_fy = resolve_tax_regime(
        declaration=SimpleNamespace(tax_regime="OLD", status="APPROVED", financial_year="2025-2026"),
        employee=SimpleNamespace(tax_regime=None),
        config=SimpleNamespace(default_tax_regime="NEW"),
        financial_year="2026-2027",
    )
    assert res_fy.regime == "NEW"
    assert res_fy.source == "ORGANIZATION_DEFAULT"

    with pytest.raises(ValueError, match="Invalid tax_regime"):
        normalize_tax_regime("EXEMPT")


def test_tax_election_rbac_guard():
    target_id = uuid.uuid4()
    other_emp_id = uuid.uuid4()
    with pytest.raises(HTTPException) as exc:
        require_tax_election_authorization(
            actor_role="manager", actor_employee_id=other_emp_id, target_employee_id=target_id
        )
    assert exc.value.status_code == 403

    # Self-election and authorized admins succeed
    require_tax_election_authorization(
        actor_role="employee", actor_employee_id=target_id, target_employee_id=target_id
    )
    require_tax_election_authorization(
        actor_role="payroll_admin", actor_employee_id=other_emp_id, target_employee_id=target_id
    )


# =============================================================================
# TASK 06 (DISC-09): Karnataka PwD PT Exemption, Verification & Privacy
# =============================================================================


def test_ka_pwd_pt_exemption_and_verification_controls():
    # Regression guard for DISC-09 root cause: KA DB StateStatutoryRule (>=25k slab != legacy DEFAULT >=15k)
    ka_db_rule = SimpleNamespace(
        id=uuid.uuid4(),
        company_id=None,
        state_code="KA",
        effective_from=date(2025, 4, 1),
        pt_slabs_json=[
            {"min_gross_paise": 0, "max_gross_paise": 2499999, "amount_paise": 0},
            {"min_gross_paise": 2500000, "max_gross_paise": None, "amount_paise": 20000, "monthly_amounts": {"2": 30000}},
        ],
        needs_ca_validation=True,
    )
    verified = StatutoryService.calculate_pt(
        2_500_000,
        state="KA",
        month=8,
        rule=ka_db_rule,
        effective_date=date(2026, 8, 1),
        is_pwd=True,
        disability_percent=40,
        pwd_certificate_ref="SECRET-UDID-9988",
        pwd_exemption_status="VERIFIED",
        pwd_exemption_valid_from=date(2026, 4, 1),
        pwd_exemption_valid_to=date(2027, 3, 31),
        require_verified_pwd=True,
    )
    assert verified["pt_paise"] == 0
    assert verified["exempt_reason"] == "PWD_DISABILITY_EXEMPT"
    assert verified["pwd_exemption_status"] == "VERIFIED"
    assert "SECRET-UDID-9988" not in str(verified)

    # Below 40% disability -> NOT exempt
    below_40 = StatutoryService.calculate_pt(
        2_500_000,
        state="KA",
        month=8,
        rule=ka_db_rule,
        effective_date=date(2026, 8, 1),
        is_pwd=True,
        disability_percent=35,
        pwd_certificate_ref="SECRET-UDID-35",
        pwd_exemption_status="VERIFIED",
        require_verified_pwd=True,
    )
    assert below_40["pt_paise"] == 20_000
    assert below_40["exempt_reason"] is None
    assert below_40["pwd_validation_issue"] == "PWD_DISABILITY_BELOW_40_PERCENT"

    # Expired cert -> NOT exempt
    expired = StatutoryService.calculate_pt(
        2_500_000,
        state="KA",
        month=8,
        rule=ka_db_rule,
        effective_date=date(2026, 8, 1),
        is_pwd=True,
        disability_percent=60,
        pwd_certificate_ref="SECRET-UDID-EXP",
        pwd_exemption_status="VERIFIED",
        pwd_exemption_valid_from=date(2024, 1, 1),
        pwd_exemption_valid_to=date(2026, 7, 31),
        require_verified_pwd=True,
    )
    assert expired["pt_paise"] == 20_000
    assert expired["pwd_validation_issue"] == "PWD_EXEMPTION_EXPIRED"

    # Unverified / missing ref -> fails safely without exempting
    unverified = StatutoryService.calculate_pt(
        2_500_000,
        state="KA",
        month=8,
        rule=ka_db_rule,
        effective_date=date(2026, 8, 1),
        is_pwd=True,
        disability_percent=70,
        pwd_certificate_ref=None,
        pwd_exemption_status="PENDING",
        require_verified_pwd=True,
    )
    assert unverified["pt_paise"] == 20_000
    assert unverified["exempt_reason"] is None


# =============================================================================
# TASK 07 (DISC-10): Gratuity 4y + 240d Continuous Service & Evidence Gate
# =============================================================================


def test_gratuity_4y240d_unit_and_evidence_gate():
    start = date(2021, 12, 1)
    # Resignation at 4y 239d with 239 worked days (< 240) -> ineligible (not promoted to 5y)
    res_239 = gratuity_review(
        Decimal("40000"),
        Decimal("0"),
        start,
        date(2026, 7, 27),
        policy_cap=Decimal("2000000"),
        statutory_wage=Decimal("40000"),
        worked_days_in_final_year=239,
        attendance_evidence_status="VERIFIED",
    )
    assert res_239["eligible_estimate"] is False
    assert res_239["amount_paise"] == 0

    end_258 = date(2026, 8, 15)
    # Missing evidence -> review gate (eligible_estimate=None)
    missing = gratuity_review(
        Decimal("40000"),
        Decimal("0"),
        start,
        end_258,
        policy_cap=Decimal("2000000"),
        statutory_wage=Decimal("40000"),
        attendance_evidence_status="MISSING",
    )
    assert missing["eligible_estimate"] is None
    assert missing["amount_paise"] == 0
    assert "GRATUITY_ATTENDANCE_EVIDENCE_REQUIRED" in missing["reason_codes"]

    # Verified 240+ worked days -> deemed 5 years + judicial review flag
    verified_240 = gratuity_review(
        Decimal("40000"),
        Decimal("0"),
        start,
        end_258,
        policy_cap=Decimal("2000000"),
        statutory_wage=Decimal("40000"),
        worked_days_in_final_year=240,
        attendance_evidence_status="VERIFIED",
    )
    assert verified_240["eligible_estimate"] is True
    assert verified_240["amount_paise"] == 11_538_462
    assert "GRATUITY_4Y_240D_JUDICIAL_REVIEW_REQUIRED" in verified_240["reason_codes"]


# =============================================================================
# TASK 08 (DISC-12): Code on Wages 2019 Sec 2(y) 50% Rule
# =============================================================================


def test_code_on_wages_sec2y_50pct_matrix():
    cfg = SimpleNamespace(
        labour_code_enabled=True,
        min_basic_wage_ratio=Decimal("0.5000"),
        excluded_allowance_components_json=["HRA", "CONVEYANCE", "OVERTIME", "STATUTORY_BONUS", "COMMISSION"],
    )
    # 1. Special Allowance IS included remuneration under Sec 2(y): Basic 25% + HRA 20% + SA 55% => 80% wages
    res1 = StatutoryService.apply_labour_code_wage_rule(
        gross_remuneration_paise=2_000_000,
        basic_paise=500_000,
        allowances={"HRA": 400_000, "SPECIAL_ALLOWANCE": 1_100_000},
        config=cfg,
        effective_date=date(2026, 8, 1),
    )
    assert res1["statutory_wages_paise"] == 1_600_000
    assert res1["excess_paise"] == 0

    # 2. Sub-ceiling case (Gross 18,000, Basic 4,500, HRA 3,600, SA 9,900 -> 14,400 < 15,000 PF cap)
    res2 = StatutoryService.apply_labour_code_wage_rule(
        gross_remuneration_paise=1_800_000,
        basic_paise=450_000,
        allowances={"HRA": 360_000, "SPECIAL_ALLOWANCE": 990_000},
        config=cfg,
        effective_date=date(2026, 8, 1),
    )
    assert res2["statutory_wages_paise"] == 1_440_000

    # 3. Pure exclusion overflow: Basic 30% + HRA 70% + SA 0% -> 20% excess add-back = 50%
    res3 = StatutoryService.apply_labour_code_wage_rule(
        gross_remuneration_paise=3_000_000,
        basic_paise=900_000,
        allowances={"HRA": 2_100_000, "SPECIAL_ALLOWANCE": 0},
        config=cfg,
        effective_date=date(2026, 8, 1),
    )
    assert res3["excess_paise"] == 600_000
    assert res3["statutory_wages_paise"] == 1_500_000

    # 4. Reimbursements excluded from remuneration denominator & never converted to wages
    res4 = StatutoryService.apply_labour_code_wage_rule(
        gross_remuneration_paise=3_500_000,
        basic_paise=1_500_000,
        allowances={"HRA": 1_500_000, "REIMBURSEMENT": 500_000},
        config=cfg,
        effective_date=date(2026, 8, 1),
    )
    assert res4["non_remuneration_paise"] == 500_000
    assert res4["gross_remuneration_paise"] == 3_000_000
    assert res4["excess_paise"] == 0
    assert res4["statutory_wages_paise"] == 1_500_000

    # 5. Pre-2025-11-21 effective date fails safe to legacy Basic + DA
    res5 = StatutoryService.apply_labour_code_wage_rule(
        gross_remuneration_paise=2_000_000,
        basic_paise=500_000,
        allowances={"HRA": 400_000, "SPECIAL_ALLOWANCE": 1_100_000},
        config=cfg,
        effective_date=date(2025, 11, 20),
    )
    assert res5["labour_code_enabled"] is False
    assert res5["statutory_wages_paise"] == 500_000


# =============================================================================
# TASK 09: ESI Rule 52 Daily-Rated, Piece-Rated, and Monthly Time-Rated
# =============================================================================


def test_esi_rule52_basis_boundaries():
    # Daily-rated <= Rs.176/day -> EE share exempt, ER share still 3.25%
    daily_176 = StatutoryService.calculate_esi(
        gross_monthly_paise=457_600,
        wage_basis="DAILY_RATED",
        daily_rate_paise=17_600,
        worked_days=26,
        as_of_date=date(2026, 8, 31),
    )
    assert daily_176["employee_share_exempt"] is True
    assert daily_176["employee_esi_paise"] == 0
    assert daily_176["employer_esi_paise"] > 0

    # Daily-rated Rs.177/day -> EE share payable
    daily_177 = StatutoryService.calculate_esi(
        gross_monthly_paise=460_200,
        wage_basis="DAILY_RATED",
        daily_rate_paise=17_700,
        worked_days=26,
        as_of_date=date(2026, 8, 31),
    )
    assert daily_177["employee_share_exempt"] is False
    assert daily_177["employee_esi_paise"] > 0

    # Piece-rated <= Rs.176/day -> EE share exempt
    piece = StatutoryService.calculate_esi(
        gross_monthly_paise=350_000,
        wage_basis="PIECE_RATED",
        piece_rate_wages_paise=350_000,
        worked_days=22,  # 159.09/day <= 176
        as_of_date=date(2026, 8, 31),
    )
    assert piece["employee_share_exempt"] is True
    assert piece["employee_esi_paise"] == 0

    # High monthly salary with heavy LOP (e.g. Rs.15k/mo earned Rs.4k for 8 days) -> NOT exempt!
    lop_monthly = StatutoryService.calculate_esi(
        gross_monthly_paise=400_000,
        wage_basis="MONTHLY_TIME_RATED",
        full_monthly_time_rate_wage_paise=1_500_000,
        worked_days=8,
        as_of_date=date(2026, 8, 31),
    )
    assert lop_monthly["employee_share_exempt"] is False
    assert lop_monthly["employee_esi_paise"] > 0


# =============================================================================
# FULL POSTGRESQL 18 INTEGRATION TESTS (TASKS 01-10)
# =============================================================================


async def _seed_remediation_company(
    session,
    *,
    state_code: str = "KA",
    headcount: int = 35,
    labour_code_enabled: bool = False,
):
    tag = uuid.uuid4().hex[:6]
    co = Company(id=uuid.uuid4(), name=f"RemTest {tag}")
    ent = LegalEntity(id=uuid.uuid4(), company_id=co.id, name=f"Ent {tag}", code=f"RT-{tag}", state_code=state_code)
    br = Branch(
        id=uuid.uuid4(),
        company_id=co.id,
        legal_entity_id=ent.id,
        name=f"Branch {tag}",
        code=f"BR-{tag}",
        state_code=state_code,
        establishment_type="SHOPS_COMMERCIAL",
        establishment_employee_count=headcount,
    )
    cfg = StatutoryComplianceConfig(
        id=uuid.uuid4(),
        company_id=co.id,
        pt_state=state_code,
        effective_from=date(2025, 11, 21),
        is_active=True,
        require_attendance_for_payroll=False,
        labour_code_enabled=labour_code_enabled,
        min_basic_wage_ratio=Decimal("0.5000"),
    )
    session.add_all([co, ent, br, cfg])
    await session.flush()
    actor_id = await seed_payroll_actor(session, co.id)
    return co, ent, br, cfg, actor_id, tag


@pytest.mark.asyncio
async def test_postgres_tds_carryforward_unpaid_cancelled_and_same_month():
    async with migrated_session() as db:
        co, ent, br, cfg, actor_id, tag = await _seed_remediation_company(db, state_code="KA", headcount=60)
        checker_id = await seed_payroll_actor(db, co.id)
        emp = Employee(
            id=uuid.uuid4(),
            company_id=co.id,
            legal_entity_id=ent.id,
            branch_id=br.id,
            employee_id=f"TDS-{tag}",
            first_name="Asha",
            last_name="Rao",
            department="Engineering",
            designation="Engineer",
            personal_email=f"asha_{tag}@test.local",
            phone=f"91{uuid.uuid4().int % 10**8:08d}",
            state_code="KA",
            joining_date=date(2024, 1, 1),
            gender="FEMALE",
            tax_regime="OLD",
            pf_higher_wage_opted=True,
            pf_wage_ceiling_applicable=False,
            uan_number="109123456789",
            status="ACTIVE",
            is_active=True,
        )
        db.add(emp)
        db.add(EmployeeBankAccount(id=uuid.uuid4(), employee_id=emp.id, account_holder_name="Asha Rao", account_number="1234567890", ifsc_code="HDFC0000001", bank_name="HDFC", is_primary=True))
        db.add(
            Compensation(
                id=uuid.uuid4(),
                company_id=co.id,
                employee_id=emp.id,
                ctc_annual_paise=1_200_000_000,
                basic_monthly_paise=50_000_000,
                hra_monthly_paise=25_000_000,
                special_allowance_monthly_paise=25_000_000,
                effective_date=date(2025, 4, 1),
                status="ACTIVE",
            )
        )
        db.add(
            EmployeeForm11Declaration(
                id=uuid.uuid4(),
                company_id=co.id,
                employee_id=emp.id,
                declaration_date=date(2024, 1, 1),
                previous_epf_member=True,
                previous_eps_member=True,
                verification_status="VERIFIED",
            )
        )
        p_aug = PayrollPeriod(id=uuid.uuid4(), company_id=co.id, legal_entity_id=ent.id, name="Aug 26", start_date=date(2026, 8, 1), end_date=date(2026, 8, 31), pay_date=date(2026, 8, 31), period_month=8, period_year=2026, status="OPEN")
        p_sep = PayrollPeriod(id=uuid.uuid4(), company_id=co.id, legal_entity_id=ent.id, name="Sep 26", start_date=date(2026, 9, 1), end_date=date(2026, 9, 30), pay_date=date(2026, 9, 30), period_month=9, period_year=2026, status="OPEN")
        p_dec = PayrollPeriod(id=uuid.uuid4(), company_id=co.id, legal_entity_id=ent.id, name="Dec 26", start_date=date(2026, 12, 1), end_date=date(2026, 12, 31), pay_date=date(2026, 12, 31), period_month=12, period_year=2026, status="OPEN")
        db.add_all([p_aug, p_sep, p_dec])
        await db.commit()

        # 1. Aug run finalized WITHOUT bank payment_date -> unpaid finalized TDS must carry to Dec
        r_aug = await PayrollRunService.create_run(db, p_aug.id, company_id=co.id, user_id=actor_id, user_role="hr_admin")
        await PayrollRunService.validate_run(db, r_aug.id, company_id=co.id)
        await PayrollRunService.execute_run_calculation(db, r_aug.id, company_id=co.id, user_id=actor_id, user_role="hr_admin")
        await PayrollRunService.submit_for_approval(db, r_aug.id, company_id=co.id, user_id=actor_id, user_role="hr_admin")
        await PayrollRunService.approve_run(db, r_aug.id, company_id=co.id, user_id=checker_id, user_role="finance_admin")
        await PayrollRunService.finalize_run(db, r_aug.id, company_id=co.id, user_id=checker_id, user_role="finance_admin")

        pre_aug = (await db.execute(select(PayrollRunEmployee).where(PayrollRunEmployee.run_id == r_aug.id))).scalar_one()
        assert pre_aug.deductions_breakup["tax_regime"] == "OLD"
        assert pre_aug.deductions_breakup["tax_regime_source"] == "EMPLOYEE_ELECTION"
        aug_tds = int(pre_aug.deductions_breakup["tds_paise"])

        # 2. Sep run calculated and CANCELLED -> must NOT pollute Dec YTD
        r_sep = await PayrollRunService.create_run(db, p_sep.id, company_id=co.id, user_id=actor_id, user_role="hr_admin")
        await PayrollRunService.validate_run(db, r_sep.id, company_id=co.id)
        await PayrollRunService.execute_run_calculation(db, r_sep.id, company_id=co.id, user_id=actor_id, user_role="hr_admin")
        await PayrollRunService.cancel_run(db, r_sep.id, company_id=co.id, user_id=actor_id, user_role="finance_admin")

        # 3. Dec run must see EXACTLY aug_tds (not 0 and not aug+sep!)
        r_dec = await PayrollRunService.create_run(db, p_dec.id, company_id=co.id, user_id=actor_id, user_role="hr_admin")
        await PayrollRunService.validate_run(db, r_dec.id, company_id=co.id)
        await PayrollRunService.execute_run_calculation(db, r_dec.id, company_id=co.id, user_id=actor_id, user_role="hr_admin")
        pre_dec = (await db.execute(select(PayrollRunEmployee).where(PayrollRunEmployee.run_id == r_dec.id))).scalar_one()
        tds_acc = pre_dec.deductions_breakup["tds_accounting"]
        assert tds_acc["prior_finalized_tds_paise"] == aug_tds
        assert tds_acc["prior_paid_tds_paise"] == 0
        assert tds_acc["prior_unpaid_finalized_tds_paise"] == aug_tds


@pytest.mark.asyncio
async def test_postgres_ka_pwd_pt_lwf_threshold_esi_daily_and_ecr_admin():
    async with migrated_session() as db:
        co, ent, br, cfg, actor_id, tag = await _seed_remediation_company(db, state_code="KA", headcount=35)
        await StatutoryService.seed_state_statutory_rules(db)

        # Employee 1: KA PwD with VERIFIED 60% cert (gross Rs.25,000 -> PT=0, Dec LWF=Rs.50)
        e_pwd = Employee(
            id=uuid.uuid4(), company_id=co.id, legal_entity_id=ent.id, branch_id=br.id,
            employee_id=f"PWD-{tag}", first_name="Jatin", last_name="Mehta", department="Engineering", designation="Engineer",
            personal_email=f"pwd_{tag}@test.local", phone=f"92{uuid.uuid4().int % 10**8:08d}",
            state_code="KA", joining_date=date(2024, 1, 1), is_pwd=True, disability_percent=60,
            pwd_certificate_ref="UDID-KA-2026-0001", pwd_exemption_status="VERIFIED",
            pwd_exemption_valid_from=date(2026, 4, 1), pwd_verified_by=actor_id, pwd_verified_at=datetime.now(UTC),
            uan_number="108123456789", status="ACTIVE", is_active=True,
        )
        # Employee 2: KA DAILY_RATED Rs.160/day (gross Rs.4,960 -> ESI EE=0, ER>0, Dec LWF=Rs.50 because branch headcount=35 >= 10)
        e_daily = Employee(
            id=uuid.uuid4(), company_id=co.id, legal_entity_id=ent.id, branch_id=br.id,
            employee_id=f"DAY-{tag}", first_name="Raju", last_name="Gowda", department="Engineering", designation="Engineer",
            personal_email=f"day_{tag}@test.local", phone=f"93{uuid.uuid4().int % 10**8:08d}",
            state_code="KA", joining_date=date(2024, 1, 1), esi_wage_basis="DAILY_RATED", esi_daily_rate_paise=16_000,
            uan_number="107123456789", status="ACTIVE", is_active=True,
        )
        db.add_all([e_pwd, e_daily])
        for e, bp, gp in [(e_pwd, 1_250_000, 2_500_000), (e_daily, 496_000, 496_000)]:
            db.add(Compensation(id=uuid.uuid4(), company_id=co.id, employee_id=e.id, ctc_annual_paise=gp * 12, basic_monthly_paise=bp, hra_monthly_paise=(gp - bp), effective_date=date(2025, 4, 1), status="ACTIVE"))
            db.add(EmployeeForm11Declaration(id=uuid.uuid4(), company_id=co.id, employee_id=e.id, declaration_date=date(2024, 1, 1), previous_epf_member=True, previous_eps_member=True, verification_status="VERIFIED"))

        p_dec = PayrollPeriod(id=uuid.uuid4(), company_id=co.id, legal_entity_id=ent.id, name="Dec 26", start_date=date(2026, 12, 1), end_date=date(2026, 12, 31), pay_date=date(2026, 12, 31), period_month=12, period_year=2026, status="OPEN")
        db.add(p_dec)
        await db.commit()

        r_dec = await PayrollRunService.create_run(db, p_dec.id, company_id=co.id, user_id=actor_id, user_role="hr_admin")
        await PayrollRunService.validate_run(db, r_dec.id, company_id=co.id)
        await PayrollRunService.execute_run_calculation(db, r_dec.id, company_id=co.id, user_id=actor_id, user_role="hr_admin")

        rows = {
            row.employee_id: row
            for row in (await db.execute(select(PayrollRunEmployee).where(PayrollRunEmployee.run_id == r_dec.id))).scalars().all()
        }
        pwd_br = rows[e_pwd.id].deductions_breakup
        day_br = rows[e_daily.id].deductions_breakup

        # Verify KA PwD PT=0 & no sensitive ref leaked in JSON
        assert pwd_br["pt_paise"] == 0
        assert pwd_br["pt_exempt_reason"] == "PWD_DISABILITY_EXEMPT"
        assert "UDID-KA-2026-0001" not in str(pwd_br)
        # Verify encrypted column stores ciphertext at rest in PostgreSQL & decrypts via ORM
        raw_cert_val = await db.scalar(
            text("SELECT pwd_certificate_ref FROM employees WHERE id = :eid"),
            {"eid": e_pwd.id},
        )
        assert raw_cert_val is not None and raw_cert_val != "UDID-KA-2026-0001"
        assert e_pwd.pwd_certificate_ref == "UDID-KA-2026-0001"

        # Verify KA 35-employee LWF deducted (Rs.50 EE / Rs.100 ER) under Act 05/2026!
        assert pwd_br["lwf_paise"] == 5000
        assert pwd_br["employer_lwf"] == 100.0

        # Verify Daily-Rated ESI exemption propagated cleanly in PG run!
        assert day_br["esi_employee_share_exempt"] is True
        assert day_br["esi_paise"] == 0
        assert day_br["esi_wage_basis"] == "DAILY_RATED"
        assert day_br["employer_esi"] > 0

        # Verify EPF ECR A/c 1/2/10/21/22 + Rs.500 contributory uplift!
        ecr = await StatutoryService.generate_pf_ecr(db, p_dec.id, company_id=co.id, apply_admin_minimum=True)
        ab = ecr["account_breakdown"]
        assert ab["account_2_minimum_applied"] is True
        assert ab["account_2_epf_admin_paise"] == 50_000
        assert ab["account_22_edli_admin_paise"] == 0
        assert ecr["admin_reconciliation"]["challan_account_2_paise"] == 50_000

        # Nil-wage return Period -> A/c 2 Rs.75 minimum
        p_nil = PayrollPeriod(id=uuid.uuid4(), company_id=co.id, legal_entity_id=ent.id, name="Jan 27", start_date=date(2027, 1, 1), end_date=date(2027, 1, 31), pay_date=date(2027, 1, 31), period_month=1, period_year=2027, status="OPEN")
        db.add(p_nil)
        await db.commit()
        ecr_nil = await StatutoryService.generate_pf_ecr(db, p_nil.id, company_id=co.id, apply_admin_minimum=True)
        assert ecr_nil["account_breakdown"]["account_2_epf_admin_paise"] == 7500
        assert ecr_nil["account_breakdown"]["account_2_minimum_type"] == "NIL_ESTABLISHMENT_MIN_75"


@pytest.mark.asyncio
async def test_postgres_fnf_gratuity_4y240d_attendance_and_leave_evidence():
    async with migrated_session() as db:
        co, ent, br, cfg, actor_id, tag = await _seed_remediation_company(db, state_code="MH", headcount=50)
        join_dt = date(2021, 12, 1)
        lwd = date(2026, 8, 15)  # 4y 258d

        def _make_emp(suffix: str):
            eid = uuid.uuid4()
            e = Employee(
                id=eid, company_id=co.id, legal_entity_id=ent.id, branch_id=br.id,
                employee_id=f"G-{suffix}-{tag}", first_name="Grat", last_name=suffix, department="Engineering", designation="Engineer",
                personal_email=f"g_{suffix}_{tag}@test.local", phone=f"94{uuid.uuid4().int % 10**8:08d}",
                state_code="MH", joining_date=join_dt, employment_type="FULL_TIME", status="ACTIVE", is_active=True,
            )
            ex = EmployeeExit(
                id=uuid.uuid4(), company_id=co.id, employee_id=eid, last_working_date=lwd,
                personal_email=f"g_{suffix}_{tag}@test.local",
                personal_phone=f"94{uuid.uuid4().int % 10**8:08d}",
                reason="resignation", exit_type="resignation", status="HR_APPROVED",
            )
            c = Compensation(id=uuid.uuid4(), company_id=co.id, employee_id=eid, ctc_annual_paise=9_600_000, basic_monthly_paise=4_000_000, hra_monthly_paise=2_000_000, special_allowance_monthly_paise=2_000_000, effective_date=date(2021, 12, 1), status="ACTIVE")
            return e, ex, c

        e_miss, ex_miss, c_miss = _make_emp("MISS")
        e_ok, ex_ok, c_ok = _make_emp("OK")
        e_low, ex_low, c_low = _make_emp("LOW")
        db.add_all([e_miss, ex_miss, c_miss, e_ok, ex_ok, c_ok, e_low, ex_low, c_low])
        await db.flush()

        # e_ok: 220 Attendance days + 25 approved Maternity Leave days = 245 qualifying days
        anniv_4 = date(2025, 12, 1)
        for offset in range(220):
            dt = anniv_4 + timedelta(days=offset)
            db.add(Attendance(
                id=uuid.uuid4(), company_id=co.id, employee_id=e_ok.id, date=dt, status="Present",
                attendance_state="CHECKED_OUT",
                check_in_time=datetime(dt.year, dt.month, dt.day, 9, 0, tzinfo=UTC),
                check_out_time=datetime(dt.year, dt.month, dt.day, 18, 0, tzinfo=UTC),
            ))
        db.add(
            LeaveRequest(
                id=uuid.uuid4(), employee_id=e_ok.id, leave_type="Maternity Leave",
                start_date=anniv_4 + timedelta(days=220),
                end_date=anniv_4 + timedelta(days=244),
                total_days=Decimal("25.0"), reason="Paid maternity leave", status="APPROVED",
            )
        )
        # e_low: only 150 Attendance days (< 240)
        for offset in range(150):
            dt_low = anniv_4 + timedelta(days=offset)
            db.add(Attendance(
                id=uuid.uuid4(), company_id=co.id, employee_id=e_low.id, date=dt_low, status="Present",
                attendance_state="CHECKED_OUT",
                check_in_time=datetime(dt_low.year, dt_low.month, dt_low.day, 9, 0, tzinfo=UTC),
                check_out_time=datetime(dt_low.year, dt_low.month, dt_low.day, 18, 0, tzinfo=UTC),
            ))
        await db.commit()

        calc = FnfCalculationService(db)
        res_miss = await calc.calculate_settlement_for_employee(employee_id=e_miss.id, last_working_date=lwd, resignation_date=date(2026, 7, 15), exit_obj=ex_miss)
        assert res_miss["gratuity_validation"]["eligible_estimate"] is None
        assert "GRATUITY_ATTENDANCE_EVIDENCE_REQUIRED" in res_miss["gratuity_validation"]["reason_codes"]

        res_ok = await calc.calculate_settlement_for_employee(employee_id=e_ok.id, last_working_date=lwd, resignation_date=date(2026, 7, 15), exit_obj=ex_ok)
        assert res_ok["gratuity_validation"]["eligible_estimate"] is True
        assert res_ok["gratuity_paise"] == 11_538_462
        assert "GRATUITY_4Y_240D_JUDICIAL_REVIEW_REQUIRED" in res_ok["gratuity_validation"]["reason_codes"]

        res_low = await calc.calculate_settlement_for_employee(employee_id=e_low.id, last_working_date=lwd, resignation_date=date(2026, 7, 15), exit_obj=ex_low)
        assert res_low["gratuity_validation"]["eligible_estimate"] is False
        assert res_low["gratuity_paise"] == 0
        assert "GRATUITY_MINIMUM_SERVICE_NOT_MET" in res_low["gratuity_validation"]["reason_codes"]


@pytest.mark.asyncio
async def test_postgres_tax_regime_api_rbac_audit_and_pwd_privacy():
    async with migrated_session() as db:
        co, ent, br, cfg, actor_id, tag = await _seed_remediation_company(db, state_code="KA", headcount=20)
        emp = Employee(
            id=uuid.uuid4(), company_id=co.id, legal_entity_id=ent.id, branch_id=br.id,
            employee_id=f"API-{tag}", first_name="API", last_name="User", department="Engineering", designation="Engineer",
            personal_email=f"api_{tag}@test.local", phone=f"95{uuid.uuid4().int % 10**8:08d}",
            state_code="KA", joining_date=date(2024, 1, 1), tax_regime="NEW", status="ACTIVE", is_active=True,
        )
        db.add(emp)
        await db.commit()

        app = create_app()
        async def override_db():
            yield db
        claims_state = {"sub": str(actor_id), "user_id": str(actor_id), "company_id": str(co.id), "role": "manager", "employee_id": str(uuid.uuid4())}
        app.dependency_overrides[get_db_session] = override_db
        app.dependency_overrides[get_current_user_claims] = lambda: claims_state
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # 1. Manager cannot change another employee's tax regime -> 403
                denied = await client.put(
                    f"/api/v2/tax/regime/{emp.id}",
                    json={"tax_regime": "OLD", "financial_year": "2026-2027"},
                )
                assert denied.status_code == 403

                # 2. Payroll Admin CAN update regime + audit log written
                claims_state["role"] = "payroll_admin"
                allowed = await client.put(
                    f"/api/v2/tax/regime/{emp.id}",
                    json={"tax_regime": "OLD", "financial_year": "2026-2027", "reason": "Form 10IEA opt-in"},
                )
                assert allowed.status_code == 200
                assert allowed.json()["data"]["tax_regime"] == "OLD"

                logs = (
                    await db.execute(
                        select(PayrollAuditLog).where(
                            PayrollAuditLog.entity_id == emp.id,
                            PayrollAuditLog.action == "TAX_REGIME_UPDATED",
                        )
                    )
                ).scalars().all()
                assert len(logs) == 1
                assert logs[0].old_status == "NEW"
                assert logs[0].new_status == "OLD"

                # 3. PwD update rejects <40% verified and masks raw cert ref on response
                claims_state["role"] = "hr_admin"
                bad_pwd = await client.patch(
                    f"/api/v2/payroll/statutory/employee-pf/{emp.id}",
                    json={"isPwd": True, "disabilityPercent": 30, "pwdExemptionStatus": "VERIFIED", "pwdCertificateRef": "UDID-X"},
                )
                assert bad_pwd.status_code == 422

                ok_pwd = await client.patch(
                    f"/api/v2/payroll/statutory/employee-pf/{emp.id}",
                    json={"isPwd": True, "disabilityPercent": 55, "pwdExemptionStatus": "VERIFIED", "pwdCertificateRef": "UDID-SECRET-999"},
                )
                assert ok_pwd.status_code == 200
                pwd_data = ok_pwd.json()["data"]
                assert pwd_data["has_pwd_certificate"] is True
                assert "UDID-SECRET-999" not in str(pwd_data)
        finally:
            app.dependency_overrides.clear()
