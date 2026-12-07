"""Real guarded PostgreSQL checks; synthetic tenants only."""
from datetime import date
import uuid
from decimal import Decimal
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from app.models.payroll import PayCycle, Payslip, PayrollRun, AdvanceLoan, AdvanceLoanInstallment
from app.services.payroll.legacy_salary_guard import guard_legacy_period, guard_v2_against_legacy
from app.services.payroll.run_service import PayrollRunService
from test_financial_registry_postgres import registry_session
from test_payroll_lock_arrears_ot_parallel import _seed_net_edge_run, _seed_employee
from test_remaining_legacy_writers_postgres import service


@pytest.mark.asyncio
async def test_empty_legacy_period_can_acquire(registry_session):
    db=registry_session; company, emp=await _seed_employee(db)
    assert await guard_legacy_period(db,company_id=company.id,year=2026,month=9)==(date(2026,9,1),date(2026,9,30))


@pytest.mark.asyncio
async def test_direct_legacy_calculation_rejects_existing_v2_owner(registry_session):
    db=registry_session; company,emp,period,run=await _seed_net_edge_run(db,gross_paise=100000)
    cycle=PayCycle(id=uuid.uuid4(),company_id=company.id,period_month=period.period_month,period_year=period.period_year,status='DRAFT')
    db.add(cycle);await db.commit()
    with pytest.raises(HTTPException) as err:
        await service(db)._process_pay_cycle(cycle)
    assert err.value.status_code==409 and err.value.detail['code']=='LEGACY_SALARY_RECONCILIATION_REQUIRED'
    assert cycle.status=='DRAFT'


@pytest.mark.asyncio
async def test_v2_calculation_rejects_prior_legacy_totals(registry_session):
    db=registry_session; company,emp,period,run=await _seed_net_edge_run(db,gross_paise=100000)
    run_id=run.id
    cycle=PayCycle(id=uuid.uuid4(),company_id=company.id,period_month=period.period_month,period_year=period.period_year,
        status='PROCESSED',total_employees=1,total_gross=Decimal('1000'),total_net=Decimal('1000'))
    db.add(cycle);await db.commit();cycle_id=cycle.id
    with pytest.raises(HTTPException) as err:
        await PayrollRunService.execute_run_calculation(db,run_id)
    assert err.value.status_code==409 and err.value.detail['code']=='LEGACY_SALARY_RECONCILIATION_REQUIRED'
    await db.refresh(run)
    assert run.status=='FAILED'
    assert run.validation_errors[0]['code']=='LEGACY_SALARY_RECONCILIATION_REQUIRED'
    assert (await db.get(PayCycle,cycle_id)).total_net==1000


@pytest.mark.asyncio
async def test_legacy_posting_guard_preserves_existing_slip(registry_session):
    db=registry_session; company,emp=await _seed_employee(db)
    run=PayrollRun(id=uuid.uuid4(),company_id=company.id,period_month=9,period_year=2026,status='PROCESSED')
    db.add(run);await db.flush()
    slip=Payslip(id=uuid.uuid4(),company_id=company.id,payroll_run_id=run.id,employee_id=emp.id,
        payslip_number=uuid.uuid4().hex[:30],period_month=9,period_year=2026,total_days_in_month=30,paid_days=30,
        gross_earnings=1000,net_pay=1000,payment_status='PENDING')
    db.add(slip);await db.commit();sid=slip.id
    for checker in (lambda:guard_legacy_period(db,company_id=company.id,year=2026,month=9),
        lambda:guard_v2_against_legacy(db,company_id=company.id,start=date(2026,9,1),end=date(2026,9,30),labelled_month=date(2026,9,1))):
        with pytest.raises(HTTPException) as err:
            await checker()
        assert err.value.status_code==409
        assert (await db.get(Payslip,sid)).net_pay==1000
    other,_=await _seed_employee(db,code='OTHER-'+uuid.uuid4().hex[:8])
    await guard_legacy_period(db,company_id=other.id,year=2026,month=9)


@pytest.mark.asyncio
async def test_legacy_orphaned_installment_is_not_deleted(registry_session):
    db=registry_session; company,emp=await _seed_employee(db)
    cycle=PayCycle(id=uuid.uuid4(),company_id=company.id,period_month=9,period_year=2026,status='DRAFT')
    loan=AdvanceLoan(id=uuid.uuid4(),company_id=company.id,employee_id=emp.id,loan_type='LOAN',principal_amount=1000,
        outstanding_balance=750,emi_amount=250,total_installments=4,installments_paid=1,start_from_month=9,start_from_year=2026,status='ACTIVE')
    db.add_all([cycle,loan]);await db.flush()
    inst=AdvanceLoanInstallment(id=uuid.uuid4(),loan_id=loan.id,pay_cycle_id=cycle.id,period_month=9,period_year=2026,
        emi_amount=250,balance_after=750,status='DEDUCTED')
    db.add(inst);await db.commit()
    with pytest.raises(HTTPException) as err:
        await service(db)._process_pay_cycle(cycle)
    assert err.value.status_code==409
    assert (await db.get(AdvanceLoanInstallment,inst.id)).emi_amount==250
    assert (await db.get(AdvanceLoan,loan.id)).outstanding_balance==750
