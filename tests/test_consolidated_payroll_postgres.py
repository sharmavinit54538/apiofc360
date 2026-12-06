"""Isolated review settlement only; no real bank or statutory authorization."""
import uuid
from datetime import date
from decimal import Decimal
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from app.core.exceptions import ConflictException
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.payroll import AdvanceLoanInstallment
from app.models.payroll_models import FullAndFinalSettlement, PayrollFinancialReversal, PayrollFinancialReservation
from app.models.user import User, UserRole
from app.services.payroll.financial_reversal_service import FinancialReversalService as R
from app.services.payroll.legacy_balance_guard import assert_leave_unowned, assert_loan_unowned
from app.services.payroll.fnf_remaining_posting_service import FnfRemainingPostingService as P
from test_financial_registry_postgres import registry_session
from test_fnf_remaining_posting_postgres import seed,finish,state,reservations,verify_posted
from payroll_migrated_db import seed_payroll_actor


async def prepare(db):
    args,ids=await seed(db)
    checker=await seed_payroll_actor(db,args['company_id'])
    user=await db.get(User,checker);user.role=UserRole.FINANCE_ADMIN
    await db.commit()
    async with P.posting_transaction(db,**args) as owner: finish(owner,args['actor_id'])
    await db.commit()
    params=dict(company_id=args['company_id'],fnf_id=args['fnf_id'],requested_by=args['actor_id'],
        approved_by=checker,reason='Synthetic unpaid reversal review',operation_id=uuid.uuid4())
    return args,ids,params


async def reversal_rows(db,fnf_id):
    return (await db.scalars(select(PayrollFinancialReversal).join(PayrollFinancialReservation,
        PayrollFinancialReservation.id==PayrollFinancialReversal.reservation_id).where(
        PayrollFinancialReservation.fnf_settlement_id==fnf_id))).all()


@pytest.mark.asyncio
async def test_review_reversal_restores_balances_and_retains_ownership(registry_session):
    db=registry_session;args,ids,params=await prepare(db)
    keys=await R.reverse_review_settlement(db,**params);await db.commit()
    leave,loan,bonus,claim=await state(db,ids)
    assert leave.balance_days==Decimal('7.50') and leave.used_days==Decimal('4.25') and leave.encashed_days==0 and leave.encashable_days==Decimal('5.25')
    assert loan.outstanding_balance==1000 and loan.installments_paid==0 and loan.status=='ACTIVE'
    assert bonus.status==claim.status=='FNF_REVERSED'
    inst=await db.scalar(select(AdvanceLoanInstallment).where(AdvanceLoanInstallment.loan_id==loan.id))
    assert inst.status=='REVERSED' and inst.emi_amount==1000 and inst.fnf_settlement_id==args['fnf_id']
    rows=await reversal_rows(db,args['fnf_id']);assert len(rows)==4 and sum(r.reversal_amount_paise for r in rows)==-364845
    assert all(r.status=='CONSUMED' for r in await reservations(db,args['fnf_id']))
    owner=await db.get(FullAndFinalSettlement,args['fnf_id'],populate_existing=True)
    assert owner.status=='REVERSED' and owner.paid_amount_paise==0
    assert set(await R.reverse_review_settlement(db,**params))==set(keys)
    with pytest.raises(HTTPException): await R.reverse_review_settlement(db,**dict(params,operation_id=uuid.uuid4()))
    assert len(await reversal_rows(db,args['fnf_id']))==4


@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['maker','tenant','payment','stale'])
async def test_reversal_rejects_before_posting(registry_session,mode):
    db=registry_session;args,ids,params=await prepare(db)
    if mode=='maker': params['approved_by']=params['requested_by']
    if mode=='tenant': params['company_id']=uuid.uuid4()
    if mode=='payment':
        owner=await db.get(FullAndFinalSettlement,args['fnf_id']);owner.payment_reference='synthetic-payment-ref';await db.commit()
    if mode=='stale':
        _,loan,_,_=await state(db,ids);loan.emi_amount=Decimal('100');await db.commit()
    with pytest.raises(HTTPException): await R.reverse_review_settlement(db,**params)
    assert not await reversal_rows(db,args['fnf_id'])
    leave,loan,bonus,claim=await state(db,ids)
    assert leave.encashed_days==Decimal('5.25') and loan.outstanding_balance==0 and bonus.status==claim.status=='FNF_POSTED'


@pytest.mark.asyncio
async def test_reversal_outer_rollback(registry_session):
    db=registry_session;args,ids,params=await prepare(db)
    await R.reverse_review_settlement(db,**params);await db.rollback()
    await verify_posted(db,args,ids)
    assert not await reversal_rows(db,args['fnf_id'])
    assert len(await R.reverse_review_settlement(db,**params))==4


@pytest.mark.asyncio
async def test_legacy_guards_hold_posted_balances(registry_session):
    db=registry_session;args,ids,params=await prepare(db)
    leave,loan,_,_=await state(db,ids)
    with pytest.raises(ConflictException): await assert_leave_unowned(db,args['company_id'],leave.employee_id)
    with pytest.raises(ConflictException): await assert_loan_unowned(db,args['company_id'],loan)


@pytest.mark.asyncio
async def test_independent_leave_policy_blocks_posting(registry_session):
    db=registry_session;args,ids=await seed(db)
    leave,_,_,_=await state(db,ids)
    db.add(EmployeeLeavePolicy(employee_id=leave.employee_id,leave_type='EL',total_days=Decimal('20'),used_days=Decimal('0'),effective_from=date(2026,1,1)))
    await db.commit()
    with pytest.raises(HTTPException) as err:
        async with P.posting_transaction(db,**args): pass
    assert err.value.detail['code']=='FNF_LEAVE_POLICY_RECONCILIATION'
    assert not await reservations(db,args['fnf_id'])
