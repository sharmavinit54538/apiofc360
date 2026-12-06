"""Disposable PostgreSQL adapter tests. Synthetic ready snapshots ONLY.

No live workflow, payment, or actual statutory approval is exercised here.
The fixture's outer transaction rolls back all synthetic rows.
"""
import uuid
from datetime import datetime, timezone
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from app.models.payroll_models import (ArrearLedger, VariableInput, FullAndFinalSettlement,
    PayrollFinancialSource, PayrollFinancialReservation)
from app.models.payroll import PayrollAuditLog
from app.models.user import User, UserRole
from app.services.fnf_calculation_service import FnfCalculationService
from app.services.payroll.full_and_final_service import FullAndFinalService
from app.services.payroll.financial_reconciliation_service import FinancialReconciliationService as R
from app.services.payroll.fnf_source_posting_service import FnfSourcePostingService as P
from test_financial_registry_postgres import registry_session
from test_payroll_lock_arrears_ot_parallel import _seed_net_edge_run
from payroll_migrated_db import seed_payroll_actor
from test_fnf_workflow_snapshot_guards import snapshot


async def seed(db):
    company, emp, period, run = await _seed_net_edge_run(db, gross_paise=4800000,
        arrear_adjustment_paise=-50000, variable_deduction_paise=25000)
    maker = run.created_by
    actor = await seed_payroll_actor(db, company.id)
    user = await db.get(User, actor)
    user.role = UserRole.FINANCE_ADMIN
    bonus = VariableInput(id=uuid.uuid4(), company_id=company.id, employee_id=emp.id,
        period_id=period.id, type='bonus', amount_paise=200000, status='APPROVED',
        description='Synthetic phase 2B bonus', source='MANUAL', is_locked=False)
    db.add(bonus)
    await db.commit()
    arrear = await db.scalar(select(ArrearLedger).where(ArrearLedger.employee_id==emp.id))
    variables = (await db.scalars(select(VariableInput).where(VariableInput.employee_id==emp.id))).all()
    entries = []
    for kind, row in [('arrear_ledger',arrear)] + [('variable_input',row) for row in variables]:
        entries.append(dict(type=kind,id=str(row.id),employee_id=str(emp.id),company_id=str(company.id),
            period=str(period.id),status=row.status,amount_paise=row.amount_paise,updated_at=str(row.updated_at or '')))
    br = snapshot().settlement_breakup
    br.update(employee_id=str(emp.id),exit_id=None,last_working_date=period.end_date.isoformat(),
        bonus_paise=200000, other_deductions_paise=75000, gross_earnings_paise=200000,
        total_deductions_paise=75000, net_payable_paise=125000,financial_sources=entries)
    owner = FullAndFinalSettlement(id=uuid.uuid4(), company_id=company.id, employee_id=emp.id,
        resignation_date=period.start_date,last_working_date=period.end_date,exit_type='resignation',
        reason='Synthetic adapter-only snapshot, not actual entitlement',status='APPROVED',
        created_by=maker,processed_by=maker,approved_by=actor,approved_at=datetime.now(timezone.utc),
        payment_status='PENDING',paid_amount_paise=0,gross_earnings_paise=200000,
        total_deductions_paise=75000,net_payable_paise=125000,settlement_breakup=br)
    db.add(owner)
    await db.commit()
    return owner.id, company.id, emp.id, actor, maker, arrear.id, bonus.id


async def claims(db, fnf_id):
    return (await db.scalars(select(PayrollFinancialReservation).where(
        PayrollFinancialReservation.fnf_settlement_id==fnf_id))).all()


def finish(owner, actor):
    # Synthetic stand-in for the FUTURE fully reconciled finalization caller.
    # This is not a production finalization test and must not be copied into APIs.
    owner.status='FINALIZED'
    owner.finalized_by=actor
    owner.finalized_at=datetime.now(timezone.utc)


@pytest.mark.asyncio
async def test_whole_sources_consumed_with_synthetic_finalization(registry_session):
    db=registry_session
    fnf, company, emp, actor, _, arrear, bonus=await seed(db)
    async with P.posting_transaction(db,company_id=company,fnf_id=fnf,actor_id=actor) as owner:
        held=await claims(db,fnf)
        assert len(held)==3 and all(r.status=='RESERVED' for r in held)
        finish(owner,actor)
    await db.commit()
    posted=await claims(db,fnf)
    assert len(posted)==3
    assert sorted(r.consumed_amount_paise for r in posted)==[-50000,25000,200000]
    assert all(r.owner_type=='FNF_SETTLEMENT' and r.payroll_run_id is None and r.status=='CONSUMED' for r in posted)
    ar=await db.get(ArrearLedger,arrear,populate_existing=True)
    assert ar.status=='APPLIED' and ar.applied_at is not None and ar.applied_run_id is None
    assert (await db.get(VariableInput,bonus,populate_existing=True)).is_locked
    assert await db.scalar(select(func.count(PayrollAuditLog.id)).where(
        PayrollAuditLog.company_id==company,PayrollAuditLog.entity_type=='FinancialReservation',
        PayrollAuditLog.action=='SOURCE_CONSUMED'))==3
    with pytest.raises(HTTPException) as duplicate:
        await R.assert_source_unowned(db,company_id=company,employee_id=emp,source_type='ARREAR',source_id=arrear)
    assert duplicate.value.detail['code']=='FINANCIAL_SOURCE_OWNED'
    with pytest.raises(HTTPException) as replay:
        async with P.posting_transaction(db,company_id=company,fnf_id=fnf,actor_id=actor):
            pytest.fail('Finalized owner must not post again')
    assert replay.value.detail['code']=='FNF_OWNER_STATE'
    assert len(await claims(db,fnf))==3
    # Existing live guard must remain closed even for this synthetic snapshot.
    with pytest.raises(HTTPException):
        FullAndFinalService._require_reconciled_breakup(await db.get(FullAndFinalSettlement,fnf))


@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['exception','no_finalize','changed_snapshot'])
async def test_atomic_failure_and_retry(registry_session, mode):
    db=registry_session
    fnf,company,emp,actor,_,arrear,bonus=await seed(db)
    with pytest.raises((HTTPException,RuntimeError)):
        async with P.posting_transaction(db,company_id=company,fnf_id=fnf,actor_id=actor) as owner:
            assert len(await claims(db,fnf))==3
            if mode=='exception':
                finish(owner,actor)
                raise RuntimeError('Synthetic failure')
            if mode=='changed_snapshot':
                finish(owner,actor)
                owner.settlement_breakup=dict(owner.settlement_breakup, net_payable_paise=1)
    assert not await claims(db,fnf)
    assert await db.scalar(select(func.count(PayrollFinancialSource.id)).where(PayrollFinancialSource.company_id==company))==0
    assert (await db.get(FullAndFinalSettlement,fnf,populate_existing=True)).status=='APPROVED'
    assert (await db.get(ArrearLedger,arrear,populate_existing=True)).status=='PENDING'
    assert not (await db.get(VariableInput,bonus,populate_existing=True)).is_locked
    async with P.posting_transaction(db,company_id=company,fnf_id=fnf,actor_id=actor) as owner:
        finish(owner,actor)
    assert len(await claims(db,fnf))==3


@pytest.mark.asyncio
@pytest.mark.parametrize('mode,expected',[
    ('stale','FNF_STALE_SOURCE'),('scope',404),('maker',403),('missing','FNF_SOURCE_SET_MISMATCH'),
    ('provisional','FNF_RECONCILIATION_REQUIRED'),('registered','FNF_SOURCE_ALREADY_REGISTERED'),
])
async def test_reject_before_any_posting(registry_session,mode,expected):
    db=registry_session
    fnf,company,emp,actor,maker,arrear,bonus=await seed(db)
    owner=await db.get(FullAndFinalSettlement,fnf)
    if mode=='stale':
        row=await db.get(VariableInput,bonus)
        row.amount_paise+=1
    elif mode=='missing':
        owner.settlement_breakup=dict(owner.settlement_breakup,financial_sources=[x for x in owner.settlement_breakup['financial_sources'] if x['id']!=str(bonus)])
    elif mode=='provisional':
        preview=await FnfCalculationService(db).calculate_settlement_for_employee(employee_id=emp,last_working_date=owner.last_working_date)
        owner.settlement_breakup=preview
        owner.gross_earnings_paise=preview['gross_earnings_paise']
        owner.total_deductions_paise=preview['total_deductions_paise']
        owner.net_payable_paise=preview['net_payable_paise']
        assert preview['calculation_is_provisional']
    elif mode=='registered':
        row=await db.get(VariableInput,bonus)
        from app.models.employee import Employee
        employee=await db.get(Employee,emp)
        db.add(PayrollFinancialSource(id=uuid.uuid4(), company_id=company,employee_id=emp,
            legal_entity_id=employee.legal_entity_id,payroll_period_id=row.period_id,
            source_type='VARIABLE_INPUT',source_id=bonus,amount_paise=row.amount_paise,
            currency='INR',source_version='historical',source_snapshot={}))
    await db.commit()
    with pytest.raises(HTTPException) as error:
        async with P.posting_transaction(db,company_id=uuid.uuid4() if mode=='scope' else company,
            fnf_id=fnf,actor_id=maker if mode=='maker' else actor):
            pytest.fail('Invalid source must not be reserved')
    assert (error.value.status_code if isinstance(expected,int) else error.value.detail['code'])==expected
    assert not await claims(db,fnf)
    assert (await db.get(FullAndFinalSettlement,fnf,populate_existing=True)).status=='APPROVED'
