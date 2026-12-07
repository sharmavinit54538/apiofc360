"""Tests for Task 11 Government Statutory Returns & Reconciliation Guardrails."""

from datetime import date
from decimal import Decimal
import uuid
import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy import text

from app.db.base import Base
from app.models.company import Branch, Company, LegalEntity
from app.models.employee import Employee
from app.models.employee_bank_account import EmployeeBankAccount
from app.models.payroll import PayrollRun, Payslip, StatutoryComplianceConfig
from app.models.payroll_compliance import ComplianceChallan
from app.models.payroll_models import Compensation, FullAndFinalSettlement, PayrollPeriod, PayrollRunEmployee
from app.models.statutory_pf_profiles import EmployeeForm11Declaration
from app.services.payroll.run_service import PayrollRunService
from app.services.payroll.statutory_returns_service import StatutoryReturnsService


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


@pytest.fixture
async def ret_db():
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
        "full_and_final_settlements", "entity_payroll_calendars", "pay_components",
        "salary_hold_releases", "overtime_policies", "overtime_entries",
        "compliance_challans", "payroll_compliance", "payroll_compliance_challans",
        "payroll_compliance_due_dates", "statutory_forms", "fnf_gratuity_authorizations",
        "employee_form11_declarations", "employee_international_worker_profiles", "pf_higher_wage_authorizations",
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


@pytest.mark.asyncio
async def test_statutory_returns_pt_lwf_pf_tds_routing_and_reconciliation(ret_db: AsyncSession):
    company = Company(id=uuid.uuid4(), name="Returns Test Pvt Ltd")
    entity = LegalEntity(id=uuid.uuid4(), company_id=company.id, name="Main Entity", code="ME-1", state_code="TN")
    branch_tn = Branch(id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id, name="Chennai GCC", code="CHN", state_code="TN", municipality_code="GCC", tan="BLRT00001A", pan="AABCR1234F")
    cfg = StatutoryComplianceConfig(
        id=uuid.uuid4(), company_id=company.id, pf_enabled=True, esi_enabled=True,
        pt_state="TN", default_tax_regime="NEW", effective_from=date(2024, 1, 1),
        is_active=True, require_attendance_for_payroll=False,
    )
    emp = Employee(
        id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id, branch_id=branch_tn.id,
        employee_id="TN-EMP-1", first_name="Karthik", last_name="Subramanian", personal_email="k@example.com",
        phone="9876543210", department="Engineering", designation="Staff",
        gender="MALE", uan_number="101234567890", pan_number="ABCDE1234F",
        joining_date=date(2024, 1, 1), status="ACTIVE", is_active=True,
    )
    comp = Compensation(
        id=uuid.uuid4(), company_id=company.id, employee_id=emp.id, ctc_annual_paise=12_000_000,
        basic_monthly_paise=500_000, hra_monthly_paise=250_000, special_allowance_monthly_paise=250_000,
        effective_date=date(2024, 1, 1), status="ACTIVE",
    )
    # 1) Historical FY 2025-2026 period -> must select FORM_24Q / FORM_16
    p_hist = PayrollPeriod(
        id=uuid.uuid4(), company_id=company.id, name="Jan 2026",
        start_date=date(2026, 1, 1), end_date=date(2026, 1, 31),
        pay_date=date(2026, 1, 31), period_month=1, period_year=2026, status="OPEN",
    )
    # 2) New Tax Year 2026-2027 period -> must select FORM_138 / FORM_130
    p_curr = PayrollPeriod(
        id=uuid.uuid4(), company_id=company.id, name="Aug 2026",
        start_date=date(2026, 8, 1), end_date=date(2026, 8, 31),
        pay_date=date(2026, 8, 31), period_month=8, period_year=2026, status="OPEN",
    )
    ret_db.add_all([company, entity, branch_tn, cfg, emp, comp, p_hist, p_curr])
    ret_db.add_all([
        EmployeeForm11Declaration(
            id=uuid.uuid4(),
            company_id=company.id,
            employee_id=emp.id,
            declaration_date=date(2024, 1, 1),
            previous_epf_member=True,
            previous_eps_member=True,
            previous_uan="101234567890",
            joining_date=date(2024, 1, 1),
            joining_wages_paise=500_000,
            verification_status="VERIFIED",
        ),
        EmployeeBankAccount(
            id=uuid.uuid4(),
            employee_id=emp.id,
            account_holder_name="Karthik Subramanian",
            account_number="123456789012",
            ifsc_code="HDFC0000123",
            bank_name="HDFC Bank",
            is_primary=True,
        ),
        ComplianceChallan(
            id=uuid.uuid4(), company_id=company.id, period_id=p_hist.id, challan_type="TDS_CHALLAN",
            period_month=1, period_year=2026, bsr_code="0123456", challan_serial_number="000101",
            payment_date=date(2026, 2, 7), total_amount=Decimal("5000.00"),
        ),
        ComplianceChallan(
            id=uuid.uuid4(), company_id=company.id, period_id=p_curr.id, challan_type="TDS_CHALLAN",
            period_month=8, period_year=2026, bsr_code="0123456", challan_serial_number="000202",
            payment_date=date(2026, 9, 7), total_amount=Decimal("5000.00"),
        ),
    ])
    await ret_db.commit()

    run_hist = await PayrollRunService.create_run(ret_db, p_hist.id, company_id=company.id)
    val_hist = await PayrollRunService.validate_run(ret_db, run_hist.id, company_id=company.id)
    assert val_hist["has_blocking_errors"] is False, val_hist["issues"]
    await PayrollRunService.execute_run_calculation(ret_db, run_hist.id, company_id=company.id)

    run_curr = await PayrollRunService.create_run(ret_db, p_curr.id, company_id=company.id)
    val_curr = await PayrollRunService.validate_run(ret_db, run_curr.id, company_id=company.id)
    assert val_curr["has_blocking_errors"] is False, val_curr["issues"]
    await PayrollRunService.execute_run_calculation(ret_db, run_curr.id, company_id=company.id)

    pt_ret = await StatutoryReturnsService.generate_pt_state_return(ret_db, period_id=p_curr.id, company_id=company.id)
    assert pt_ret["auto_submitted"] is False
    assert pt_ret["filing_mode"] == "DRAFT_EXPORT_ONLY"
    assert pt_ret["reconciled"] is True
    assert pt_ret["states"][0]["municipalities"] == ["GCC"]
    assert "Form 14" in pt_ret["content"]

    lwf_ret = await StatutoryReturnsService.generate_lwf_state_return(ret_db, period_id=p_curr.id, company_id=company.id)
    assert lwf_ret["auto_submitted"] is False
    assert lwf_ret["reconciled"] is True

    pf_ret = await StatutoryReturnsService.generate_pf_reconciled_ecr_package(ret_db, period_id=p_curr.id, company_id=company.id)
    assert pf_ret["auto_submitted"] is False and pf_ret["reconciled"] is True

    q_hist = await StatutoryReturnsService.generate_tds_quarterly_return(ret_db, period_id=p_hist.id, company_id=company.id)
    assert q_hist["form_type"] == "FORM_24Q"
    assert q_hist["filename"].startswith("Form24Q_")

    q_curr = await StatutoryReturnsService.generate_tds_quarterly_return(ret_db, period_id=p_curr.id, company_id=company.id)
    assert q_curr["form_type"] == "FORM_138"
    assert q_curr["filename"].startswith("Form138_")

    a_hist = await StatutoryReturnsService.generate_tds_annual_certificate(ret_db, employee_id=emp.id, financial_year="2025-2026", company_id=company.id, period_id=p_hist.id)
    assert a_hist["form_type"] == "FORM_16" and a_hist["auto_submitted"] is False

    a_curr = await StatutoryReturnsService.generate_tds_annual_certificate(ret_db, employee_id=emp.id, financial_year="2026-2027", company_id=company.id, period_id=p_curr.id)
    assert a_curr["form_type"] == "FORM_130" and a_curr["auto_submitted"] is False

    #Tamper check: mismatching Payslip vs PayrollRunEmployee triggers reconciled=False
    ps = (await ret_db.execute(Payslip.__table__.select().where(Payslip.payroll_run_id == run_curr.id))).fetchone()
    await ret_db.execute(Payslip.__table__.update().where(Payslip.id == ps.id).values(professional_tax=Decimal("999.00")))
    await ret_db.commit()
    pt_bad = await StatutoryReturnsService.generate_pt_state_return(ret_db, period_id=p_curr.id, company_id=company.id)
    assert pt_bad["reconciled"] is False
    assert len(pt_bad["reconciliation_mismatches"]) == 1
