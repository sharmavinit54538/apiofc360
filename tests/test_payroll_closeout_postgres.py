"""Disposable DB only: tax ownership and mixed statutory engine load."""
import json
import os
import time
import uuid
from collections import Counter
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import select, func, update
from app.models.company import Company
from app.models.payroll import EmployeeInvestmentDeclaration, Payslip, StatutoryComplianceConfig
from app.models.payroll_compliance import StateStatutoryRule
from app.models.payroll_models import Compensation, PayrollRunEmployee
from app.services.fnf_calculation_service import FnfCalculationService
from app.services.payroll.run_service import PayrollRunService
from test_financial_registry_postgres import registry_session
from test_payroll_lock_arrears_ot_parallel import _employee, _seed_net_edge_run


@pytest.mark.asyncio
async def test_foreign_tax_declaration_blocks_regular_and_fnf(registry_session):
    db = registry_session
    company, emp, period, run = await _seed_net_edge_run(db, gross_paise=4800000)
    company_id, emp_id, run_id = company.id, emp.id, run.id
    foreign = Company(id=uuid.uuid4(), name="Synthetic foreign declaration owner")
    db.add(foreign)
    await db.flush()
    db.add(EmployeeInvestmentDeclaration(id=uuid.uuid4(), company_id=foreign.id,
        employee_id=emp_id, financial_year="2026-2027", tax_regime="OLD"))
    await db.commit()
    preview = await FnfCalculationService(db).calculate_settlement_for_employee(
        employee_id=emp_id, last_working_date=period.end_date)
    assert "TAX_DECLARATION_TENANT_MISMATCH" in preview["finalization_blockers"]
    assert preview["calculation_is_provisional"] is True
    with pytest.raises(HTTPException) as err:
        await PayrollRunService.execute_run_calculation(db, run_id, company_id=company_id)
    assert err.value.status_code == 409
    assert err.value.detail["code"] == "TAX_DECLARATION_TENANT_MISMATCH"
    assert await db.scalar(select(func.count(Payslip.id)).where(Payslip.payroll_run_id==run_id)) == 0
    assert await db.scalar(select(func.count(PayrollRunEmployee.id)).where(PayrollRunEmployee.run_id==run_id)) == 0


# Explicit synthetic configuration, NOT a statement of legal rates or state rules.
# Monthly salary is all basic; PF full basic is deliberately enabled for this fixture.
# (gross, employee PF, employee ESI, PT, LWF, TDS) all integer paise.
PROFILES = (
    (1200000, 144000, 9000, 10000, 1000, 0),
    (1500000, 180000, 11300, 10000, 1000, 0),
    (3000000, 360000, 0, 20000, 1000, 0),
)


def expected(profile):
    gross, pf, esi, pt, lwf, tds = profile
    deductions = pf + esi + pt + lwf + tds
    return gross, deductions, gross - deductions


@pytest.mark.asyncio
async def test_mixed_statutory_engine_benchmark(registry_session):
    db = registry_session
    count = int(os.environ.get("OFC360_MIXED_COUNT", "30"))
    assert 3 <= count <= 100000
    started = time.perf_counter()
    company, emp, period, run = await _seed_net_edge_run(db,
        gross_paise=PROFILES[0][0], statutory_enabled=True)
    company_id, run_id, first_id = company.id, run.id, emp.id
    emp.state_code = "MH"
    emp.gender = "MALE"
    emp.pan_number = None
    emp.is_pf_eligible = True
    emp.pf_membership_active = True
    config = await db.scalar(select(StatutoryComplianceConfig).where(
        StatutoryComplianceConfig.company_id == company_id))
    config.pf_on_full_basic = True
    config.labour_code_enabled = False
    config.esi_wage_ceiling = Decimal("21000")
    config.pt_state = "MH"
    config.default_tax_regime = "NEW"
    db.add(StateStatutoryRule(company_id=company_id, state_code="MH", state_name="Synthetic benchmark rule",
        effective_from=date(2020,1,1), pt_slabs_json=[
            {"min_gross_paise":0,"max_gross_paise":2000000,"amount_paise":10000},
            {"min_gross_paise":2000001,"max_gross_paise":None,"amount_paise":20000}],
        lwf_employee_paise=1000, lwf_employer_paise=2000,
        lwf_frequency="MONTHLY", lwf_applicable_months=list(range(1,13)),
        needs_ca_validation=True, is_active=True))
    # Exact expected profile keyed by employee ID, not inferred from returned amounts.
    people_profiles = {first_id: 0}
    for offset in range(1,count,250):
        people, comps = [], []
        for i in range(offset,min(count,offset+250)):
            profile_index = i % len(PROFILES)
            gross = PROFILES[profile_index][0]
            person = _employee(company_id, code=f"MIX-{i:06d}-{uuid.uuid4().hex[:8]}")
            person.phone = f"{9000000000+i:010d}"
            person.pan_number = None
            person.state_code = "MH"
            person.gender = "MALE"
            person.is_pf_eligible = True
            person.pf_membership_active = True
            people_profiles[person.id] = profile_index
            people.append(person)
            comps.append(Compensation(id=uuid.uuid4(),company_id=company_id,employee_id=person.id,
                ctc_annual_paise=gross*12,basic_monthly_paise=gross,hra_monthly_paise=0,
                special_allowance_monthly_paise=0,status="ACTIVE",effective_date=date(2024,1,1)))
        db.add_all(people); await db.flush(); db.add_all(comps); await db.flush()
    await db.commit()
    setup = time.perf_counter()-started
    started = time.perf_counter()
    result = await PayrollRunService.execute_run_calculation(db, run_id, company_id=company_id)
    elapsed = time.perf_counter()-started
    assert result.status == "PROCESSED"
    totals = [0,0,0]
    counts = Counter()
    seen = set()
    stmt = select(PayrollRunEmployee.employee_id, PayrollRunEmployee.company_id,
        PayrollRunEmployee.gross_earnings_paise, PayrollRunEmployee.total_deductions_paise,
        PayrollRunEmployee.net_pay_paise, PayrollRunEmployee.deductions_breakup,
        Payslip.company_id, Payslip.gross_earnings, Payslip.total_deductions, Payslip.net_pay,
        Payslip.employee_pf, Payslip.employee_esi, Payslip.professional_tax, Payslip.tds,
        Payslip.payment_status).join(Payslip, (Payslip.payroll_run_id==PayrollRunEmployee.run_id)&
        (Payslip.employee_id==PayrollRunEmployee.employee_id)).where(PayrollRunEmployee.run_id==run_id)
    rows = await db.stream(stmt.execution_options(yield_per=1000))
    async for row in rows:
        eid, tenant, gross, deductions, net, breakup, slip_tenant, sg, sd, sn, spf, sesi, spt, stds, payment = row
        assert tenant==slip_tenant==company_id and eid in people_profiles and eid not in seen
        seen.add(eid)
        idx = people_profiles[eid]; profile = PROFILES[idx]
        assert (gross,deductions,net)==expected(profile), (idx,gross,deductions,net)
        assert tuple(breakup[k] for k in ("pf_paise","esi_paise","pt_paise","lwf_paise","tds_paise"))==profile[1:]
        assert tuple(x*100 for x in (sg,sd,sn))==expected(profile)
        assert tuple(x*100 for x in (spf,sesi,spt,stds))==(profile[1],profile[2],profile[3],profile[5])
        assert payment!="PAID"
        counts[idx]+=1
        for j,value in enumerate((gross,deductions,net)): totals[j]+=value
    assert len(seen)==count==result.total_employees
    assert await db.scalar(select(func.count(Payslip.id)).where(Payslip.payroll_run_id==run_id))==count
    assert await db.scalar(select(func.count(PayrollRunEmployee.id)).where(PayrollRunEmployee.run_id==run_id))==count
    assert tuple(totals)==(result.total_gross_paise,result.total_deductions_paise,result.total_net_paise)
    report=dict(employee_count=count, profile_counts=dict(counts),engine_seconds=round(elapsed,3),
        employees_per_second=round(count/elapsed,3),setup_seconds=round(setup,3),
        gross_paise=totals[0],deductions_paise=totals[1],net_paise=totals[2],
        synthetic=True, concurrency=1, database="payroll_verify_f0d28ca51a70",
        scope="Three synthetic salaries, configured PF/ESI/PT/LWF, zero TDS, no loans or bank payments; no legal certification.")
    target=Path("verification/payroll-closeout");target.mkdir(parents=True,exist_ok=True)
    path=target/("mixed-"+datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")+".json")
    path.write_text(json.dumps(report,indent=2),encoding="utf-8")
    print("MIXED_BENCHMARK_RESULT:",json.dumps(report),"REPORT:",path)
