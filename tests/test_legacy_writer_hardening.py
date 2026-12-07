"""Tests for Task 17 — Legacy PayrollService._process_pay_cycle Statutory Remediation."""

from datetime import date
from decimal import Decimal
import uuid
import pytest
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from app.core.exceptions import ValidationException
from app.db.base import Base
from app.models.company import Branch, Company, LegalEntity
from app.models.employee import Employee
from app.models.employee_bank_account import EmployeeBankAccount
from app.models.payroll import (
    EmployeeInvestmentDeclaration,
    PayCycle,
    Payslip,
    SalaryStructure,
    StatutoryComplianceConfig,
)
from app.models.statutory_pf_profiles import EmployeeForm11Declaration
from app.services.payroll_service import PayrollService


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


@pytest.fixture
async def legacy_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    tables = [t for t in Base.metadata.sorted_tables if t.name in {
        "users", "companies", "legal_entities", "branches", "employees",
        "employee_exits", "employee_entity_transfers", "employee_bank_accounts",
        "pay_cycles", "payroll_runs", "payroll_run_employees", "payslips",
        "payroll_periods", "payroll_validation_exceptions", "payroll_audit_logs",
        "statutory_compliance_configs", "state_statutory_rules", "financial_year_tax_rules",
        "salary_structures", "payroll_attendance_inputs", "overtime_entries",
        "bonus_awards", "reimbursement_claims", "deduction_components",
        "advance_loans", "advance_loan_installments",
        "employee_investment_declarations", "employee_ytd_salaries",
        "financial_source_registrations", "employee_form11_declarations",
        "employee_international_worker_profiles", "pf_higher_wage_authorizations",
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
async def test_legacy_writer_uses_authoritative_fy_pf_esi_pt_tds_and_fails_closed(legacy_db: AsyncSession):
    company = Company(id=uuid.uuid4(), name="Legacy Hardening Test")
    entity = LegalEntity(id=uuid.uuid4(), company_id=company.id, name="LE1", code="LE1", state_code="TN")
    branch_tn_gcc = Branch(
        id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id,
        name="Chennai GCC", code="GCC", state_code="TN", municipality_code="GCC",
    )
    branch_tn_missing = Branch(
        id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id,
        name="No Mun Branch", code="TNX", state_code="TN",
    )
    cfg = StatutoryComplianceConfig(
        id=uuid.uuid4(), company_id=company.id, pf_enabled=True, esi_enabled=True,
        pt_state="TN", default_tax_regime="NEW", effective_from=date(2024, 1, 1), is_active=True,
    )
    # 1) Employee with Rs 20,000 basic (tests S.O. 5109(E) ceiling) & Rs 10L annual New Regime
    #    In Jan 2026 (FY 2025-26), Tax Year 2025-26 New Regime <=12L rebate makes TDS Rs 0,
    #    whereas old stub hardcoded Rs 7L rebate (wrongly deducting thousands per month!).
    #    Also tests ESI 0.75% of 21,000 = 157.50 -> Rule 51 next-rupee Rs 158 (not 157.50).
    emp = Employee(
        id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id, branch_id=branch_tn_gcc.id,
        employee_id="LEG-1", first_name="Asha", last_name="Rao", personal_email="asha@example.com",
        phone="9876543210", department="Ops", designation="Lead",
        gender="FEMALE", uan_number="101234567890", joining_date=date(2024, 1, 1),
        status="ACTIVE", is_active=True,
    )
    sal = SalaryStructure(
        id=uuid.uuid4(), company_id=company.id, employee_id=emp.id,
        annual_ctc=Decimal("1080000.00"), basic_monthly=Decimal("45000.00"),
        hra_monthly=Decimal("22500.00"), conveyance_monthly=Decimal("2500.00"),
        special_allowance_monthly=Decimal("20000.00"), annual_bonus=Decimal("0.00"),
        tax_regime="NEW", effective_from=date(2024, 1, 1), is_active=True,
    )
    bank = EmployeeBankAccount(
        id=uuid.uuid4(), employee_id=emp.id, account_holder_name="Asha Rao",
        account_number="1234567890", ifsc_code="HDFC0000123", bank_name="HDFC", is_primary=True,
    )
    decl_jan2026 = EmployeeInvestmentDeclaration(
        id=uuid.uuid4(), company_id=company.id, employee_id=emp.id,
        financial_year="2025-2026", section_80c=Decimal("0.00"),
    )
    cycle_jan = PayCycle(
        id=uuid.uuid4(), company_id=company.id, period_month=1, period_year=2026, status="DRAFT",
    )
    legacy_db.add_all([company, entity, branch_tn_gcc, branch_tn_missing, cfg, emp, sal, bank, decl_jan2026, cycle_jan])
    await legacy_db.commit()

    svc = PayrollService.__new__(PayrollService)
    svc.db = legacy_db
    from app.repositories.payroll_repository import PayrollRepository
    svc.repo = PayrollRepository(legacy_db)

    await svc._process_pay_cycle(cycle_jan)
    slip_jan = (await legacy_db.execute(
        Payslip.__table__.select().where(Payslip.payroll_run_id == cycle_jan.id)
    )).fetchone()
    assert slip_jan is not None
    # Jan 2026 (pre-Sep 2026): PF cap Rs 15,000 => 12% = Rs 1,800.00
    assert Decimal(str(slip_jan.employee_pf)) == Decimal("1800.00")
    # Jan 2026 GCC TN half-year (>1.25L -> revised slab Rs 1,250)
    assert Decimal(str(slip_jan.professional_tax)) == Decimal("1250.00")
    # Jan 2026 (FY 2025-26): 10.8L New Regime <= 12L rebate => Rs 0 TDS
    assert Decimal(str(slip_jan.tds)) == Decimal("0.00")

    # 2) Oct 2026 -> post S.O. 5109(E) ceiling Rs 25,000 -> 12% = Rs 3,000.00
    #    Plus lower salary <=21k tests Rule 51 next-rupee ESI rounding!
    emp2 = Employee(
        id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id, branch_id=branch_tn_gcc.id,
        employee_id="LEG-2", first_name="Bala", last_name="K", personal_email="bala@example.com",
        phone="9876543211", department="Ops", designation="Assoc",
        gender="MALE", uan_number="101234567891", joining_date=date(2024, 1, 1),
        status="ACTIVE", is_active=True,
    )
    sal2 = SalaryStructure(
        id=uuid.uuid4(), company_id=company.id, employee_id=emp2.id,
        annual_ctc=Decimal("252000.00"), basic_monthly=Decimal("10000.00"),
        hra_monthly=Decimal("5000.00"), conveyance_monthly=Decimal("1000.00"),
        special_allowance_monthly=Decimal("5000.00"), annual_bonus=Decimal("0.00"),
        tax_regime="NEW", effective_from=date(2024, 1, 1), is_active=True,
    )
    cycle_oct = PayCycle(
        id=uuid.uuid4(), company_id=company.id, period_month=10, period_year=2026, status="DRAFT",
    )
    legacy_db.add_all([emp2, sal2, cycle_oct])
    await legacy_db.commit()

    await svc._process_pay_cycle(cycle_oct)
    slips_oct = {
        r.employee_id: r for r in (await legacy_db.execute(
            Payslip.__table__.select().where(Payslip.payroll_run_id == cycle_oct.id)
        )).fetchall()
    }
    assert Decimal(str(slips_oct[emp.id].employee_pf)) == Decimal("3000.00")
    # Gross Rs 21,000 * 0.0075 = Rs 157.50 -> Rule 51 ceil Rs 158.00
    assert Decimal(str(slips_oct[emp2.id].employee_esi)) == Decimal("158.00")

    # 3) Missing TN municipality on branch fails closed with ValidationException and writes 0 payslips
    emp2.branch_id = branch_tn_missing.id
    cycle_nov = PayCycle(
        id=uuid.uuid4(), company_id=company.id, period_month=11, period_year=2026, status="DRAFT",
    )
    legacy_db.add(cycle_nov)
    await legacy_db.commit()
    with pytest.raises(ValidationException, match="municipality"):
        await svc._process_pay_cycle(cycle_nov)
    slips_nov = (await legacy_db.execute(
        Payslip.__table__.select().where(Payslip.payroll_run_id == cycle_nov.id)
    )).fetchall()
    assert len(slips_nov) == 0

    # 4) Rejected Form 11 fails closed
    emp2.branch_id = branch_tn_gcc.id
    legacy_db.add(EmployeeForm11Declaration(
        id=uuid.uuid4(), company_id=company.id, employee_id=emp2.id,
        declaration_date=date(2024, 1, 1), verification_status="REJECTED",
    ))
    cycle_dec = PayCycle(
        id=uuid.uuid4(), company_id=company.id, period_month=12, period_year=2026, status="DRAFT",
    )
    legacy_db.add(cycle_dec)
    await legacy_db.commit()
    with pytest.raises(ValidationException, match="PF_FORM11_REJECTED"):
        await svc._process_pay_cycle(cycle_dec)
