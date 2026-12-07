"""Comprehensive unit and DB-backed tests for All-India PT, TN Municipality PT, and MP Annual PT."""

from datetime import date
import calendar
import uuid
import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy import text

@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"

from app.db.base import Base
from app.models.company import Branch, Company, EmployeeEntityTransfer, LegalEntity
from app.models.employee import Employee
from app.models.payroll import PayrollRun, Payslip, StatutoryComplianceConfig
from app.models.payroll_models import Compensation, PayrollPeriod, PayrollRunEmployee
from app.services.payroll.lwf_catalog import ALL_INDIA_JURISDICTION_CODES
from app.services.payroll.pt_catalog import PT_JURISDICTION_META, TN_MUNICIPALITIES
from app.services.payroll.run_service import PayrollRunService
from app.services.payroll.statutory_service import StatutoryService as S


@pytest.fixture
async def pt_db():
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


def test_all_36_pt_jurisdictions_registered():
    assert set(PT_JURISDICTION_META.keys()) == set(ALL_INDIA_JURISDICTION_CODES)


@pytest.mark.parametrize("code", ["AR", "DL", "GA", "HR", "HP", "RJ", "UK", "UP", "JK", "LA", "CH", "AN", "DH", "LD", "CG"])
def test_non_pt_jurisdictions_and_chhattisgarh_exempt_return_zero(code):
    res = S.calculate_pt(5_000_000, code, 6, gender="MALE", effective_date=date(2026, 6, 1))
    assert res["pt_paise"] == 0
    assert res["state_code"] == code


@pytest.mark.parametrize(
    ("state", "gross_paise", "month", "extra", "expected_pt"),
    [
        ("AP", 1_500_000, 6, {}, 0),
        ("AP", 1_800_000, 6, {}, 15_000),
        ("AP", 2_500_000, 6, {}, 20_000),
        ("SK", 2_000_000, 6, {}, 0),
        ("SK", 2_500_000, 6, {}, 12_500),
        ("SK", 3_500_000, 6, {}, 15_000),
        ("SK", 4_500_000, 6, {}, 20_000),
        ("TR", 1_000_000, 6, {}, 15_000),
        ("TR", 2_000_000, 6, {}, 20_800),
        ("MZ", 1_600_000, 6, {}, 19_500),
        ("NL", 800_000, 6, {}, 11_000),
        ("BR", 2_500_000, 4, {"annual_salary_paise": 60_000_000}, 16_600),
        ("JH", 2_500_000, 4, {"annual_salary_paise": 60_000_000}, 15_000),
        ("KL", 2_500_000, 8, {"half_yearly_income_paise": 1_500_000}, 32_000),
        ("KL", 2_500_000, 8, {"half_yearly_income_paise": 12_500_000}, 125_000),
        ("KL", 2_500_000, 6, {"half_yearly_income_paise": 12_500_000}, 0),
        ("PY", 2_500_000, 12, {"half_yearly_income_paise": 15_000_000}, 25_000),
        ("PB", 2_500_000, 6, {"annual_salary_paise": 35_000_000, "regime": "NEW"}, 0),
        ("PB", 4_500_000, 6, {"annual_salary_paise": 54_000_000, "regime": "NEW"}, 20_000),
    ],
)
def test_newly_completed_state_and_ut_pt_calculations(state, gross_paise, month, extra, expected_pt):
    res = S.calculate_pt(gross_paise, state, month, gender="MALE", effective_date=date(2026, month, 1), **extra)
    assert res["pt_paise"] == expected_pt


def test_pt_exemptions_and_constitutional_2500_cap_with_prev_employer():
    ka_senior = S.calculate_pt(4_000_000, "KA", 6, effective_date=date(2026, 6, 1), age=60)
    assert (ka_senior["pt_paise"], ka_senior["exempt_reason"]) == (0, "SENIOR_CITIZEN_AGE_60_EXEMPT")

    mh_pwd = S.calculate_pt(4_000_000, "MH", 6, gender="MALE", effective_date=date(2026, 6, 1), is_pwd=True)
    assert (mh_pwd["pt_paise"], mh_pwd["exempt_reason"]) == (0, "PWD_DISABILITY_EXEMPT")

    armed = S.calculate_pt(4_000_000, "AP", 6, effective_date=date(2026, 6, 1), is_armed_forces_exempt=True)
    assert (armed["pt_paise"], armed["exempt_reason"]) == (0, "ARMED_FORCES_EXEMPT")

    capped = S.calculate_pt(
        4_000_000, "MH", 2, gender="MALE", effective_date=date(2026, 2, 1),
        ytd_pt_paise=120_000, previous_employer_pt_paise=115_000,
    )
    assert capped["pt_paise"] == 15_000  # 250_000 - 235_000 = Rs 150
    assert capped["constitutional_cap_applied"] is True


def test_tamil_nadu_municipality_pt_versions_and_fail_closed():
    assert "GCC" in TN_MUNICIPALITIES
    pre = S.calculate_pt(500_000, "TN", 8, effective_date=date(2024, 8, 1), municipality="Chennai", half_yearly_income_paise=2_500_000)
    assert (pre["pt_paise"], pre["municipality_code"]) == (13_500, "GCC")

    post = S.calculate_pt(500_000, "TN", 1, effective_date=date(2025, 1, 1), municipality="GCC", half_yearly_income_paise=2_500_000)
    assert (post["pt_paise"], post["municipality_code"]) == (18_000, "GCC")

    non_deduction_month = S.calculate_pt(500_000, "TN", 11, effective_date=date(2026, 11, 1), municipality="Coimbatore", half_yearly_income_paise=4_800_000)
    assert non_deduction_month["pt_paise"] == 0
    assert non_deduction_month["half_year_assessed_pt_paise"] == 93_000

    with pytest.raises(ValueError, match="municipality"):
        S.calculate_pt(500_000, "TN", 8, effective_date=date(2026, 8, 1), half_yearly_income_paise=4_800_000)


@pytest.mark.asyncio
async def test_mp_annual_and_tn_municipality_run_service_end_to_end(pt_db: AsyncSession):
    company = Company(id=uuid.uuid4(), name="Compliance Test Pvt Ltd")
    entity = LegalEntity(id=uuid.uuid4(), company_id=company.id, name="Test Entity", code="TE-1", state_code="MP")
    br_mp = Branch(id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id, name="Indore HQ", code="IND", state_code="MP", city="Indore")
    br_tn = Branch(id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id, name="Chennai Hub", code="CHN", state_code="TN", municipality_code="GCC")
    br_missing_tn = Branch(id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id, name="Missing Mun", code="MISTN", state_code="TN")
    cfg = StatutoryComplianceConfig(
        id=uuid.uuid4(), company_id=company.id, pf_enabled=False, esi_enabled=False, pt_state="MP",
        default_tax_regime="NEW", effective_from=date(2024, 1, 1), is_active=True, require_attendance_for_payroll=False,
    )
    emp_mp = Employee(
        id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id, branch_id=br_mp.id,
        employee_id="MP-1", first_name="Raj", last_name="Verma", personal_email="raj@example.com",
        phone="9876543210", department="Engineering", designation="Engineer",
        gender="MALE", joining_date=date(2024, 1, 1), status="ACTIVE", is_active=True,
    )
    emp_tn = Employee(
        id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id, branch_id=br_tn.id,
        employee_id="TN-1", first_name="Ananya", last_name="Iyer", personal_email="ananya@example.com",
        phone="9876543211", department="Engineering", designation="Engineer",
        gender="FEMALE", joining_date=date(2024, 1, 1), status="ACTIVE", is_active=True,
    )
    pt_db.add_all([company, entity, br_mp, br_tn, br_missing_tn, cfg, emp_mp, emp_tn])
    for eid, amt in ((emp_mp.id, 3_500_000), (emp_tn.id, 800_000)):
        pt_db.add(Compensation(
            id=uuid.uuid4(), company_id=company.id, employee_id=eid, ctc_annual_paise=amt * 12,
            basic_monthly_paise=amt // 2, hra_monthly_paise=amt // 4, special_allowance_monthly_paise=amt - (amt // 2) - (amt // 4),
            effective_date=date(2025, 4, 1), status="ACTIVE",
        ))
    # August H1 period for TN + MP (annual = 4.2L > 4L => MP Rs 208; TN HY = 48k => Rs 930)
    period = PayrollPeriod(
        id=uuid.uuid4(), company_id=company.id, name="Aug 2026",
        start_date=date(2026, 8, 1), end_date=date(2026, 8, 31),
        pay_date=date(2026, 8, 31), period_month=8, period_year=2026, status="OPEN",
    )
    pt_db.add(period)
    await pt_db.commit()

    run = await PayrollRunService.create_run(pt_db, period.id, company_id=company.id)
    val = await PayrollRunService.validate_run(pt_db, run.id, company_id=company.id)
    assert val["has_blocking_errors"] is False, val["issues"]

    await PayrollRunService.execute_run_calculation(pt_db, run.id, company_id=company.id)
    run_emps = {
        r.employee_id: r for r in (await pt_db.execute(
            PayrollRunEmployee.__table__.select().where(PayrollRunEmployee.run_id == run.id)
        )).fetchall()
    }
    assert run_emps[emp_mp.id].deductions_breakup["pt_paise"] == 20_800  # Rs 208/mo (> Rs 4L annual)
    assert run_emps[emp_tn.id].deductions_breakup["pt_paise"] == 93_000  # Rs 930 GCC H1 revised slab

    # Work-location transfer to MH + Missing TN municipality blocking check
    pt_db.add(EmployeeEntityTransfer(
        id=uuid.uuid4(), company_id=company.id, employee_id=emp_mp.id,
        from_legal_entity_id=entity.id, to_legal_entity_id=entity.id,
        from_branch_id=br_mp.id, to_branch_id=br_missing_tn.id,
        effective_date=date(2026, 9, 1), reason="Transfer to Chennai unconfigured site",
    ))
    period_sep = PayrollPeriod(
        id=uuid.uuid4(), company_id=company.id, name="Sep 2026",
        start_date=date(2026, 9, 1), end_date=date(2026, 9, 30),
        pay_date=date(2026, 9, 30), period_month=9, period_year=2026, status="OPEN",
    )
    pt_db.add(period_sep)
    await pt_db.commit()

    run_sep = await PayrollRunService.create_run(pt_db, period_sep.id, company_id=company.id)
    val_sep = await PayrollRunService.validate_run(pt_db, run_sep.id, company_id=company.id)
    assert val_sep["has_blocking_errors"] is True
    assert any(i["code"] == "STATUTORY_PT_COMPLIANCE_BLOCKED" for i in val_sep["issues"])


def test_tamil_nadu_25_municipal_corporations_and_unverified_local_body_guard():
    from app.services.payroll.pt_catalog import TN_MUNICIPALITIES, evaluate_tn_municipality_pt, resolve_tn_municipality

    assert len(TN_MUNICIPALITIES) == 25
    for corp in (
        "GCC", "COIMBATORE", "MADURAI", "TRICHY", "SALEM", "TIRUNELVELI", "VELLORE",
        "THOOTHUKUDI", "TIRUPPUR", "ERODE", "DINDIGUL", "THANJAVUR", "HOSUR",
        "NAGERCOIL", "AVADI", "TAMBARAM", "SIVAKASI", "KARUR", "KANCHEEPURAM",
        "CUDDALORE", "KUMBAKONAM", "TIRUVANNAMALAI", "PUDUKKOTTAI", "NAMAKKAL", "KARAIKUDI",
    ):
        assert resolve_tn_municipality(corp) is not None
        out = evaluate_tn_municipality_pt(
            municipality=corp,
            half_yearly_income_paise=4_800_000,
            month=8,
            on_date=date(2026, 8, 1),
        )
        assert out["pt_paise"] == 93_000

    with pytest.raises(ValueError, match="Tamil Nadu PT requires reviewed municipality"):
        evaluate_tn_municipality_pt(
            municipality="UNVERIFIED_TOWN_PANCHAYAT",
            half_yearly_income_paise=4_800_000,
            month=8,
            on_date=date(2026, 8, 1),
        )


@pytest.mark.asyncio
async def test_lwf_establishment_level_floor_and_thresholds_integration(pt_db):
    company = Company(id=uuid.uuid4(), name="EstLwfCo")
    entity = LegalEntity(id=uuid.uuid4(), company_id=company.id, name="EstLwf India", code="EST-LWF", state_code="MP")
    br_mp = Branch(
        id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id,
        code="MP-BPL", name="Bhopal Est", state_code="MP", city="Bhopal",
        establishment_type="COMMERCIAL", establishment_employee_count=12,
    )
    cfg = StatutoryComplianceConfig(
        company_id=company.id, pt_state="MADHYA PRADESH", is_active=True,
        effective_from=date(2025, 1, 1), require_attendance_for_payroll=False,
    )
    pt_db.add_all([company, entity, br_mp, cfg])
    await pt_db.flush()

    period = PayrollPeriod(
        id=uuid.uuid4(), company_id=company.id, name="Dec 2026 MP LWF",
        start_date=date(2026, 12, 1), end_date=date(2026, 12, 31),
        pay_date=date(2026, 12, 31), period_month=12, period_year=2026, status="OPEN",
    )
    pt_db.add(period)
    run = PayrollRun(
        id=uuid.uuid4(), company_id=company.id, period_id=period.id,
        run_number=f"LWF-{uuid.uuid4().hex[:6]}", period_month=12, period_year=2026, status="PROCESSED",
    )
    pt_db.add(run)
    await pt_db.flush()

    for idx in range(3):
        emp = Employee(
            id=uuid.uuid4(), company_id=company.id, legal_entity_id=entity.id, branch_id=br_mp.id,
            employee_id=f"MP-LWF-{idx}", first_name="MP", last_name=f"Emp{idx}",
            personal_email=f"mplwf{idx}_{uuid.uuid4().hex[:4]}@ex.com", phone="9000000001",
            department="Ops", designation="Exec", gender="MALE",
            joining_date=date(2024, 1, 1), status="ACTIVE", is_active=True,
        )
        pt_db.add(emp)
        await pt_db.flush()
        pt_db.add(Payslip(
            id=uuid.uuid4(), company_id=company.id, payroll_run_id=run.id, employee_id=emp.id,
            payslip_number=f"PSLWF-{idx}-{uuid.uuid4().hex[:4]}", period_month=12, period_year=2026,
            total_days_in_month=31, paid_days=31, gross_earnings=25000, net_pay=24000,
        ))
    await pt_db.commit()

    lwf_sum = await S.get_lwf_summary(pt_db, period.id, company_id=company.id)
    assert lwf_sum["employee_lwf_paise"] == 3_000  # 3 employees x Rs 10
    # MP employer establishment minimum floor of Rs 2,500 applies across establishment (3 x Rs 50 = Rs 150 -> floored to Rs 2,500)
    assert lwf_sum["employer_lwf_paise"] == 250_000
    assert lwf_sum["states"][0]["employer_floor_topup_paise"] == 235_000
