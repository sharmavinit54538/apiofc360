"""Tests for Task 14 (Atomic Rollback), Task 18 (FnF E2E), and Task 19 (Historical Immutability)."""

from datetime import date, datetime, timezone
from decimal import Decimal
import uuid
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from app.core.exit_state_machine import ExitStatus
from app.db.base import Base
from app.models.company import Branch, Company, LegalEntity
from app.models.employee import Employee
from app.models.employee_bank_account import EmployeeBankAccount
from app.models.exit import EmployeeExit
from app.models.payroll import PayrollRun, Payslip, StatutoryComplianceConfig
from app.models.payroll_compliance import FinancialYearTaxRule, StateStatutoryRule
from app.models.payroll_models import Compensation, FullAndFinalSettlement, PayrollPeriod, PayrollRunEmployee
from app.models.statutory_pf_profiles import EmployeeForm11Declaration
from app.models.user import User, UserAccountStatus, UserRole
from app.schemas.payroll_v2.full_and_final import ExitDetails
from app.services.payroll.cycle_service import PayrollCycleService
from app.services.payroll.full_and_final_service import FullAndFinalService
from app.services.payroll.run_service import PayrollRunService
from app.services.payroll.statutory_service import StatutoryService


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


@pytest.fixture
async def phase2_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    tables = [t for t in Base.metadata.sorted_tables if t.name in {
        "users", "companies", "legal_entities", "branches", "employees",
        "employee_exits", "employee_entity_transfers", "employee_bank_accounts",
        "payroll_periods", "payroll_runs", "payroll_run_employees", "payslips",
        "payroll_validation_exceptions", "payroll_audit_logs", "payroll_settings_history",
        "statutory_compliance_configs", "state_statutory_rules", "financial_year_tax_rules",
        "salary_structures", "compensations", "compensation_revisions", "variable_inputs",
        "arrear_ledgers", "advance_loans", "advance_loan_installments",
        "employee_investment_declarations", "employee_ytd_salaries", "payroll_attendance_inputs",
        "full_and_final_settlements", "fnf_settlements", "fnf_gratuity_authorizations",
        "entity_payroll_calendars", "pay_components", "salary_hold_releases",
        "overtime_policies", "overtime_entries", "employee_form11_declarations",
        "employee_international_worker_profiles", "pf_higher_wage_authorizations",
        "financial_source_registrations", "payroll_payment_transactions",
        "leave_requests", "employee_leave_balances",
        "attendances", "attendance_regularization_requests", "shifts",
        "shift_allowance_policies", "comp_off_ledgers",
        "payroll_financial_sources", "payroll_financial_reservations",
    }]
    seen = set()
    default_restore, index_restore = [], []
    for table in tables:
        for idx in list(table.indexes):
            if idx.name in seen:
                table.indexes.remove(idx)
                index_restore.append((table, idx))
            else:
                seen.add(idx.name)
        for col in table.columns:
            if col.server_default is not None and hasattr(col.server_default, "arg") and "::jsonb" in str(col.server_default.arg):
                default_restore.append((col.server_default, col.server_default.arg))
                col.server_default.arg = text(str(col.server_default.arg).replace("::jsonb", ""))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sc: Base.metadata.create_all(sc, tables=tables))
    finally:
        for sd, orig in default_restore:
            sd.arg = orig
        for tbl, idx in index_restore:
            tbl.indexes.add(idx)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


async def _seed_company_with_actors(db: AsyncSession):
    company = Company(id=uuid.uuid4(), name="Immutability Co")
    entity = LegalEntity(id=uuid.uuid4(), company_id=company.id, name="Entity 1", code="E1", state_code="MH")
    branch = Branch(id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id, name="Mumbai", code="BOM", state_code="MH")
    maker = User(
        id=uuid.uuid4(), company_id=company.id, name="Maker", email=f"m_{uuid.uuid4().hex[:6]}@ex.com",
        phone="9111111111", password_hash="x", role=UserRole.PAYROLL_ADMIN,
        account_status=UserAccountStatus.ACTIVE.value, is_active=True,
    )
    checker = User(
        id=uuid.uuid4(), company_id=company.id, name="Checker", email=f"c_{uuid.uuid4().hex[:6]}@ex.com",
        phone="9222222222", password_hash="x", role=UserRole.FINANCE_ADMIN,
        account_status=UserAccountStatus.ACTIVE.value, is_active=True,
    )
    cfg = StatutoryComplianceConfig(
        id=uuid.uuid4(), company_id=company.id, pf_enabled=True, esi_enabled=False,
        pt_state="MH", default_tax_regime="NEW", effective_from=date(2024, 1, 1),
        is_active=True, require_attendance_for_payroll=False,
    )
    emp = Employee(
        id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id, branch_id=branch.id,
        employee_id="IMM-1", first_name="Rohan", last_name="Mehta", personal_email="r@ex.com",
        phone="9876543210", department="Eng", designation="SDE", gender="MALE",
        uan_number="101234567890", joining_date=date(2020, 1, 1), status="ACTIVE", is_active=True,
    )
    comp = Compensation(
        id=uuid.uuid4(), company_id=company.id, employee_id=emp.id, ctc_annual_paise=72_000_000,
        basic_monthly_paise=4_000_000, hra_monthly_paise=1_500_000, special_allowance_monthly_paise=500_000,
        effective_date=date(2024, 1, 1), status="ACTIVE",
    )
    f11 = EmployeeForm11Declaration(
        id=uuid.uuid4(), company_id=company.id, employee_id=emp.id,
        declaration_date=date(2024, 1, 1), previous_epf_member=True, previous_eps_member=True,
        previous_uan="101234567890", joining_date=date(2020, 1, 1),
        joining_wages_paise=4_000_000, verification_status="VERIFIED",
    )
    bank = EmployeeBankAccount(
        id=uuid.uuid4(), employee_id=emp.id, account_holder_name="Rohan Mehta",
        account_number="123456789012", ifsc_code="HDFC0000123", bank_name="HDFC", is_primary=True,
    )
    db.add_all([company, entity, branch, maker, checker, cfg, emp, comp, f11, bank])
    await db.commit()
    return company, maker, checker, emp


@pytest.mark.asyncio
async def test_atomic_rollback_on_mid_run_audit_failure(phase2_db: AsyncSession, monkeypatch):
    company, maker, _checker, _emp = await _seed_company_with_actors(phase2_db)
    period = PayrollPeriod(
        id=uuid.uuid4(), company_id=company.id, name="Jul 2026",
        start_date=date(2026, 7, 1), end_date=date(2026, 7, 31),
        pay_date=date(2026, 7, 31), period_month=7, period_year=2026, status="OPEN",
    )
    phase2_db.add(period)
    await phase2_db.commit()
    run = await PayrollRunService.create_run(phase2_db, period.id, company_id=company.id, user_id=maker.id)
    val = await PayrollRunService.validate_run(phase2_db, run.id, company_id=company.id)
    assert val["has_blocking_errors"] is False

    commit_calls = [0]
    orig_commit = phase2_db.commit
    async def fail_on_final_commit(*args, **kwargs):
        commit_calls[0] += 1
        if commit_calls[0] == 2:
            raise RuntimeError("Simulated mid-transaction audit outage")
        return await orig_commit(*args, **kwargs)
    monkeypatch.setattr(phase2_db, "commit", fail_on_final_commit)

    with pytest.raises(RuntimeError, match="Simulated mid-transaction audit outage"):
        await PayrollRunService.execute_run_calculation(phase2_db, run.id, user_id=maker.id, company_id=company.id)
    await phase2_db.rollback()
    assert await phase2_db.scalar(select(func.count(Payslip.id)).where(Payslip.payroll_run_id == run.id)) == 0
    assert await phase2_db.scalar(select(func.count(PayrollRunEmployee.id)).where(PayrollRunEmployee.run_id == run.id)) == 0


@pytest.mark.asyncio
async def test_historical_finalized_immutability_against_rule_seed_and_reopen(phase2_db: AsyncSession):
    company, maker, checker, _emp = await _seed_company_with_actors(phase2_db)
    period = PayrollPeriod(
        id=uuid.uuid4(), company_id=company.id, name="Feb 2026",
        start_date=date(2026, 2, 1), end_date=date(2026, 2, 28),
        pay_date=date(2026, 2, 28), period_month=2, period_year=2026, status="OPEN",
    )
    phase2_db.add(period)
    await phase2_db.commit()

    run = await PayrollRunService.create_run(phase2_db, period.id, company_id=company.id, user_id=maker.id)
    await PayrollRunService.validate_run(phase2_db, run.id, company_id=company.id)
    await PayrollRunService.execute_run_calculation(phase2_db, run.id, user_id=maker.id, company_id=company.id)
    await PayrollRunService.submit_for_approval(phase2_db, run.id, user_id=maker.id, user_role="payroll_admin", company_id=company.id)
    await PayrollRunService.approve_run(phase2_db, run.id, user_id=checker.id, user_role="finance_admin", company_id=company.id)
    await PayrollRunService.finalize_run(phase2_db, run.id, user_id=checker.id, user_role="finance_admin", company_id=company.id)

    before_slip = (await phase2_db.execute(select(Payslip).where(Payslip.payroll_run_id == run.id))).scalar_one()
    before_pt = before_slip.professional_tax
    before_tds = before_slip.tds
    before_net = before_slip.net_pay

    # Lock period & verify cycle_service blocks reopening and unlocking finalized period
    await PayrollCycleService.lock_cycle(phase2_db, period.id, user_id=checker.id, company_id=company.id)
    with pytest.raises(HTTPException) as err_reopen:
        await PayrollCycleService.reopen_cycle(phase2_db, period.id, reason="Try tamper", user_id=checker.id, company_id=company.id)
    assert err_reopen.value.status_code == 409
    with pytest.raises(HTTPException) as err_unlock:
        await PayrollCycleService.unlock_attendance(phase2_db, period.id, reason="Try unlock", user_id=checker.id, company_id=company.id)
    assert err_unlock.value.status_code == 409

    # Updating StateStatutoryRule or FinancialYearTaxRule + seeding must NOT mutate historical finalized payslips
    phase2_db.add(StateStatutoryRule(
        id=uuid.uuid4(), company_id=company.id, state_code="MH", state_name="Maharashtra Overwrite",
        effective_from=date(2020, 1, 1),
        pt_slabs_json=[{"min_gross_paise": 0, "max_gross_paise": None, "amount_paise": 99900}],
        lwf_employee_paise=0, lwf_employer_paise=0, lwf_frequency="MONTHLY", lwf_applicable_months=[],
        needs_ca_validation=False, is_active=True,
    ))
    phase2_db.add(FinancialYearTaxRule(
        id=uuid.uuid4(), company_id=company.id, financial_year="2025-2026", regime="NEW",
        slabs_json=[{"up_to_paise": None, "rate": 0.30}], standard_deduction_paise=0,
        rebate_87a_limit_paise=0, rebate_87a_max_paise=0, chapter_via_limits_json={}, surcharge_slabs_json=[],
        cess_rate=Decimal("0.04"), needs_ca_validation=False, is_active=True,
    ))
    await phase2_db.commit()
    await StatutoryService.seed_state_statutory_rules(phase2_db)

    with pytest.raises(HTTPException) as err_replay:
        await PayrollRunService.execute_run_calculation(phase2_db, run.id, user_id=maker.id, company_id=company.id)
    assert err_replay.value.status_code == 409

    after_slip = (await phase2_db.execute(select(Payslip).where(Payslip.payroll_run_id == run.id))).scalar_one()
    assert (after_slip.professional_tax, after_slip.tds, after_slip.net_pay) == (before_pt, before_tds, before_net)
    assert after_slip.professional_tax == Decimal("300.00")


@pytest.mark.asyncio
async def test_fnf_full_lifecycle_and_exit_sync(phase2_db: AsyncSession):
    company, maker, checker, emp = await _seed_company_with_actors(phase2_db)
    exit_emp = Employee(
        id=uuid.uuid4(), company_id=company.id, legal_entity_id=emp.legal_entity_id, branch_id=emp.branch_id,
        employee_id="FNF-1", first_name="Sneha", last_name="Kapoor", personal_email="s@ex.com",
        phone="9876543211", department="Eng", designation="SDE", gender="FEMALE",
        uan_number="101234567899", joining_date=date(2025, 1, 1), status="ACTIVE", is_active=True,
    )
    phase2_db.add(exit_emp)
    await phase2_db.flush()
    phase2_db.add(Compensation(
        id=uuid.uuid4(), company_id=company.id, employee_id=exit_emp.id, ctc_annual_paise=7_200_000,
        basic_monthly_paise=400_000, hra_monthly_paise=150_000, special_allowance_monthly_paise=50_000,
        effective_date=date(2025, 1, 1), status="ACTIVE",
    ))
    exit_obj = EmployeeExit(
        id=uuid.uuid4(), company_id=company.id, employee_id=exit_emp.id,
        last_working_date=date(2026, 8, 15),
        reason="Career growth",
        personal_email="s@ex.com",
        personal_phone="9876543211",
        exit_type="resignation",
        notice_period_days_required=45, notice_period_days_served=45,
        status=ExitStatus.FNF_PENDING.value,
    )
    phase2_db.add(exit_obj)
    await phase2_db.commit()

    exit_details = ExitDetails(
        resignationDate=date(2026, 7, 1),
        lastWorkingDate=date(2026, 8, 15),
        exitType="resignation",
        reason="Career growth",
        noticePeriodDaysRequired=45,
        noticePeriodDaysServed=45,
        shortfallDays=0,
    )
    fnf = await FullAndFinalService.create_settlement(
        phase2_db, employee_id=exit_emp.id, exit_details=exit_details,
        exit_id=exit_obj.id, user_id=maker.id, company_id=company.id,
    )
    fnf = await FullAndFinalService.calculate_settlement(
        phase2_db, fnf.id, user_id=maker.id, company_id=company.id,
    )
    assert fnf.status == "CALCULATED"
    fnf = await FullAndFinalService.submit_for_review(
        phase2_db, fnf.id, user_id=maker.id, user_role="payroll_admin", company_id=company.id,
    )
    assert fnf.status == "UNDER_REVIEW"
    fnf = await FullAndFinalService.approve_settlement(
        phase2_db, fnf.id, user_id=checker.id, user_role="finance_admin", company_id=company.id,
    )
    assert fnf.status == "APPROVED"
    # Provisional/unreconciled FnF without CA validation must fail closed before mutating ExitStatus
    with pytest.raises(HTTPException) as err_fin:
        await FullAndFinalService.finalize_settlement(
            phase2_db, fnf.id, user_id=checker.id, user_role="finance_admin", company_id=company.id,
        )
    assert err_fin.value.status_code == 409
    assert err_fin.value.detail["code"] == "FNF_RECONCILIATION_REQUIRED"
    await phase2_db.refresh(exit_obj)
    assert exit_obj.status == ExitStatus.FNF_PENDING.value
