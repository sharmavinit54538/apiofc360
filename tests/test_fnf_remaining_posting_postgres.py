"""Real ledger mutation tests, disposable DB only, synthetic approval snapshots."""
import uuid
from datetime import datetime, timezone
from decimal import Decimal
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from app.models.leave_balance import LeaveBalance
from app.models.payroll import AdvanceLoan, AdvanceLoanInstallment, BonusAward, ReimbursementClaim
from app.models.payroll_models import FullAndFinalSettlement, PayrollFinancialReservation, PayrollFinancialSource
from app.models.user import User, UserRole
from app.services.payroll.fnf_remaining_source_evidence import leave_evidence, loan_evidence
from app.services.payroll.fnf_remaining_posting_service import FnfRemainingPostingService as P
from test_financial_registry_postgres import registry_session
from test_payroll_lock_arrears_ot_parallel import _seed_net_edge_run
from payroll_migrated_db import seed_payroll_actor
from test_fnf_workflow_snapshot_guards import snapshot

async def seed(db):
    company,emp,period,run=await _seed_net_edge_run(db,gross_paise=4800000)
    actor=await seed_payroll_actor(db,company.id)
    user=await db.get(User,actor); user.role=UserRole.FINANCE_ADMIN
    common=dict(company_id=company.id,employee_id=emp.id)
    approved=datetime.combine(period.start_date,datetime.min.time(),tzinfo=timezone.utc)
    leave=LeaveBalance(id=uuid.uuid4(),**common,leave_type='EL',year=period.end_date.year,
        allocated_days=Decimal('20'),used_days=Decimal('4.25'),carried_forward_days=Decimal('0'),
        balance_days=Decimal('7.50'),encashable=True,encashable_days=Decimal('5.25'),encashment_base='BASIC',encashment_divisor=30)
    loan=AdvanceLoan(id=uuid.uuid4(),**common,loan_type='LOAN',principal_amount=Decimal('1000'),
        outstanding_balance=Decimal('1000'),emi_amount=Decimal('250'),total_installments=4,installments_paid=0,
        start_from_month=period.period_month,start_from_year=period.period_year,status='ACTIVE',approved_by=actor)
    bonus=BonusAward(id=uuid.uuid4(),**common,amount=Decimal('2000'),status='APPROVED',approved_by=actor,
        approved_at=approved,created_at=approved)
    claim=ReimbursementClaim(id=uuid.uuid4(),**common,category='TRAVEL',claim_date=period.start_date,
        amount=Decimal('123.45'),currency='INR',status='APPROVED',payout_mode='CYCLE',approved_by=actor,approved_at=approved)
    db.add_all([leave,loan,bonus,claim]);await db.commit()
    for row in (leave,loan,bonus,claim): await db.refresh(row)
    def entry(kind,row,amount,period_ref,evidence):
        return dict(type=kind,id=str(row.id),employee_id=str(emp.id),company_id=str(company.id),amount_paise=amount,
            period=period_ref,status=str(getattr(row,'status','') or ''),updated_at=str(row.updated_at or ''),evidence=evidence)
    sources=[entry('leave_balance',leave,52500,str(leave.year),dict(leave_evidence(leave),basis='BASIC',divisor=30)),
        entry('advance_loan',loan,100000,None,loan_evidence(loan,[])),
        entry('bonus_award',bonus,200000,None,dict(approved_by=str(actor),approved_at=str(bonus.approved_at),bonus_plan_id=None)),
        entry('reimbursement_claim',claim,12345,str(claim.claim_date),dict(approved_by=str(actor),approved_at=str(claim.approved_at),payout_mode='CYCLE',currency='INR'))]
    gross=264845; net=gross-100000
    br=snapshot().settlement_breakup
    br.update(employee_id=str(emp.id),exit_id=None,last_working_date=period.end_date.isoformat(),financial_sources=sources,
        review_basic_monthly_paise=300000,leave_encashment_paise=52500,bonus_paise=200000,reimbursements_paise=12345,
        loan_recovery_paise=100000,salary_advance_recovery_paise=0,total_loan_recovery_paise=100000,
        gross_earnings_paise=gross,total_deductions_paise=100000,net_payable_paise=net)
    owner=FullAndFinalSettlement(id=uuid.uuid4(),**common,resignation_date=period.start_date,last_working_date=period.end_date,
        exit_type='resignation',reason='Synthetic remaining-source review only',status='APPROVED',created_by=run.created_by,
        processed_by=run.created_by,approved_by=actor,approved_at=approved,payment_status='PENDING',paid_amount_paise=0,
        gross_earnings_paise=gross,total_deductions_paise=100000,net_payable_paise=net,settlement_breakup=br)
    db.add(owner);await db.commit()
    return dict(company_id=company.id,fnf_id=owner.id,actor_id=actor,period_id=period.id), (leave.id,loan.id,bonus.id,claim.id)


def finish(owner,actor):
    owner.status='FINALIZED';owner.finalized_by=actor;owner.finalized_at=datetime.now(timezone.utc)


async def state(db,ids):
    return [await db.get(model,row_id,populate_existing=True) for model,row_id in zip((LeaveBalance,AdvanceLoan,BonusAward,ReimbursementClaim),ids)]


async def reservations(db,fnf_id):
    return (await db.scalars(select(PayrollFinancialReservation).where(PayrollFinancialReservation.fnf_settlement_id==fnf_id))).all()


async def verify_posted(db,args,ids):
    leave,loan,bonus,claim=await state(db,ids)
    assert leave.balance_days==Decimal('2.25') and leave.used_days==Decimal('4.25') and leave.encashed_days==Decimal('5.25')
    assert leave.encashable_days==0
    assert loan.outstanding_balance==0 and loan.installments_paid==1 and loan.status=='CLOSED'
    inst=await db.scalar(select(AdvanceLoanInstallment).where(AdvanceLoanInstallment.loan_id==loan.id))
    assert inst.fnf_settlement_id==args['fnf_id'] and inst.emi_amount==1000 and inst.status=='DEDUCTED'
    assert bonus.status==claim.status=='FNF_POSTED' and claim.paid_at is None and claim.payment_reference is None
    rows=await reservations(db,args['fnf_id']);assert len(rows)==4 and all(r.status=='CONSUMED' for r in rows)
    assert sum(r.consumed_amount_paise for r in rows)==364845
    sources=[await db.get(PayrollFinancialSource,r.financial_source_id) for r in rows]
    assert {s.source_type for s in sources}=={'LEAVE_ENCASHMENT','LOAN_RECOVERY','BONUS_AWARD','REIMBURSEMENT_CLAIM'}
    owner=await db.get(FullAndFinalSettlement,args['fnf_id'],populate_existing=True)
    assert owner.payment_status=='PENDING' and owner.paid_amount_paise==0


@pytest.mark.asyncio
async def test_remaining_sources_posted_not_paid(registry_session):
    db=registry_session;args,ids=await seed(db)
    async with P.posting_transaction(db,**args) as owner: finish(owner,args['actor_id'])
    await db.commit();await verify_posted(db,args,ids)
    with pytest.raises(HTTPException):
        async with P.posting_transaction(db,**args): pass
    assert len(await reservations(db,args['fnf_id']))==4


@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['exception','no_finalize','changed_snapshot'])
async def test_remaining_atomic_failure_then_retry(registry_session,mode):
    db=registry_session;args,ids=await seed(db)
    with pytest.raises((HTTPException,RuntimeError)):
        async with P.posting_transaction(db,**args) as owner:
            if mode=='exception': raise RuntimeError('Synthetic failure')
            if mode=='changed_snapshot':
                finish(owner,args['actor_id']);owner.settlement_breakup=dict(owner.settlement_breakup,review_basic_monthly_paise=1)
    leave,loan,bonus,claim=await state(db,ids)
    assert leave.balance_days==Decimal('7.50') and leave.encashed_days==0
    assert loan.outstanding_balance==1000 and bonus.status==claim.status=='APPROVED'
    assert not await reservations(db,args['fnf_id'])
    assert await db.scalar(select(AdvanceLoanInstallment.id).where(AdvanceLoanInstallment.loan_id==loan.id)) is None
    async with P.posting_transaction(db,**args) as owner: finish(owner,args['actor_id'])
    await db.commit();await verify_posted(db,args,ids)


@pytest.mark.asyncio
async def test_stale_leave_rejects_all_postings(registry_session):
    db=registry_session;args,ids=await seed(db)
    leave=await db.get(LeaveBalance,ids[0]);leave.balance_days=Decimal('6.50');await db.commit()
    with pytest.raises(HTTPException):
        async with P.posting_transaction(db,**args) as owner: finish(owner,args['actor_id'])
    assert not await reservations(db,args['fnf_id'])
    _,loan,bonus,claim=await state(db,ids)
    assert loan.outstanding_balance==1000 and bonus.status==claim.status=='APPROVED'


@pytest.mark.asyncio
async def test_remaining_outer_rollback_restores_every_ledger(registry_session):
    db=registry_session;args,ids=await seed(db)
    async with P.posting_transaction(db,**args) as owner: finish(owner,args['actor_id'])
    await verify_posted(db,args,ids)
    await db.rollback()
    leave,loan,bonus,claim=await state(db,ids)
    assert leave.balance_days==Decimal('7.50') and leave.encashed_days==0
    assert loan.outstanding_balance==1000 and bonus.status==claim.status=='APPROVED'
    assert not await reservations(db,args['fnf_id'])
    assert await db.scalar(select(AdvanceLoanInstallment.id).where(AdvanceLoanInstallment.loan_id==loan.id)) is None
    async with P.posting_transaction(db,**args) as owner: finish(owner,args['actor_id'])
    await db.commit();await verify_posted(db,args,ids)
