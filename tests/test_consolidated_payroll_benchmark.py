"""Actual one-tenant engine benchmark, synthetic and disposable, not capacity certification."""
import json, os, time, uuid
from pathlib import Path
from datetime import date, datetime, timezone
import pytest
from sqlalchemy import select,func
from app.models.payroll_models import Compensation, PayrollRunEmployee
from app.services.payroll.run_service import PayrollRunService
from test_financial_registry_postgres import registry_session
from test_payroll_lock_arrears_ot_parallel import _seed_net_edge_run,_employee


@pytest.mark.asyncio
async def test_single_tenant_synthetic_engine_benchmark(registry_session):
    db=registry_session
    count=int(os.environ.get('OFC360_REVIEW_BENCHMARK_COUNT','10000'))
    assert 1<=count<=100000
    start=time.perf_counter()
    company,employee,period,run=await _seed_net_edge_run(db,gross_paise=100000)
    run_id=run.id; company_id=company.id
    for offset in range(1,count,250):
        people=[];comps=[]
        for i in range(offset,min(count,offset+250)):
            person=_employee(company_id,code=f'BENCH-{i:05d}-{uuid.uuid4().hex[:8]}')
            person.phone=f'{9000000000+i:010d}';person.pan_number=None
            people.append(person)
            comps.append(Compensation(id=uuid.uuid4(),company_id=company_id,employee_id=person.id,
                ctc_annual_paise=1200000,basic_monthly_paise=100000,hra_monthly_paise=0,
                special_allowance_monthly_paise=0,status='ACTIVE',effective_date=date(2024,1,1)))
        db.add_all(people);await db.flush();db.add_all(comps);await db.flush()
    await db.commit();seed_s=time.perf_counter()-start
    start=time.perf_counter()
    result=await PayrollRunService.execute_run_calculation(db,run_id,company_id=company_id)
    elapsed=time.perf_counter()-start
    assert result.status=='PROCESSED'
    n,gross,deductions,net=(await db.execute(select(func.count(PayrollRunEmployee.id),
        func.sum(PayrollRunEmployee.gross_earnings_paise),func.sum(PayrollRunEmployee.total_deductions_paise),
        func.sum(PayrollRunEmployee.net_pay_paise)).where(PayrollRunEmployee.run_id==run_id))).one()
    assert n==count and gross==count*100000 and gross-deductions==net
    report=dict(employee_count=count,engine_seconds=round(elapsed,3),employees_per_second=round(count/elapsed,3),
        setup_seconds=round(seed_s,3),gross_paise=int(gross),deductions_paise=int(deductions),net_paise=int(net),
        database='payroll_verify_f0d28ca51a70',synthetic=True,concurrency=1,
        scope='Single tenant, uniform salary, no loans, no bank payments; not statutory certification.')
    output=Path('verification')/'payroll-consolidated';output.mkdir(parents=True,exist_ok=True)
    path=output/('benchmark-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')+'.json')
    path.write_text(json.dumps(report,indent=2),encoding='utf-8')
    print('\nBENCHMARK_RESULT:',json.dumps(report),'\nREPORT:',path)
