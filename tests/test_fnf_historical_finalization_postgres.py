"""Disposable DB only: synthetic approvals, actual posting/audit, no bank authorization."""
from datetime import date
from decimal import Decimal
import uuid
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from app.models.payroll import AdvanceLoanInstallment, PayrollAuditLog
from app.models.payroll_models import FullAndFinalSettlement, PayrollFinancialReservation
from app.models.user import User, UserRole
from app.services.payroll.full_and_final_service import FullAndFinalService as F
from app.services.payroll.financial_reversal_service import FinancialReversalService as R
from app.services.payroll.fnf_remaining_source_evidence import loan_evidence
from app.services.payroll.legacy_balance_guard import assert_loan_unowned
from app.core.exceptions import ConflictException
from test_financial_registry_postgres import registry_session
from test_fnf_remaining_posting_postgres import seed,state,reservations
from test_consolidated_payroll_postgres import reversal_rows
from payroll_migrated_db import seed_payroll_actor

async def historical_seed(db,amount,*,partial):
    args,ids=await seed(db)
    _,loan,_,_=await state(db,ids)
    owner=await db.get(FullAndFinalSettlement,args['fnf_id'])
    y,m=owner.last_working_date.year,owner.last_working_date.month
    prior_year,prior_month=(y-1,12) if m==1 else (y,m-1)
    loan.start_from_year=prior_year;loan.start_from_month=prior_month
    loan.outstanding_balance=Decimal('750');loan.installments_paid=1
    inst=AdvanceLoanInstallment(id=uuid.uuid4(),loan_id=loan.id,period_year=prior_year,period_month=prior_month,
        emi_amount=Decimal('250'),balance_after=Decimal('750'),status='DEDUCTED')
    db.add(inst);await db.commit();await db.refresh(loan);await db.refresh(inst)
    br=dict(owner.settlement_breakup);sources=[dict(x) for x in br['financial_sources']]
    source=next(x for x in sources if x['type']=='advance_loan')
    source.update(amount_paise=amount,evidence=loan_evidence(loan,[inst]),updated_at=str(loan.updated_at or ''))
    br.update(financial_sources=sources,loan_recovery_paise=amount,total_loan_recovery_paise=amount,
        total_deductions_paise=amount,net_payable_paise=br['gross_earnings_paise']-amount,
        review_allow_partial_loan_recovery=partial)
    owner.settlement_breakup=br;owner.total_deductions_paise=amount;owner.net_payable_paise=br['net_payable_paise']
    checker=await seed_payroll_actor(db,args['company_id']);user=await db.get(User,checker);user.role=UserRole.FINANCE_ADMIN
    await db.commit()
    params=dict(company_id=args['company_id'],fnf_id=args['fnf_id'],requested_by=args['actor_id'],
        approved_by=checker,reason='Synthetic historical debit reversal',operation_id=uuid.uuid4())
    return args,ids,inst.id,params

@pytest.mark.asyncio
@pytest.mark.parametrize('amount,partial,residual,status',[(75000,False,'0','CLOSED'),(12501,True,'624.99','ACTIVE')])
async def test_historical_finalize_and_unpaid_reversal(registry_session,amount,partial,residual,status):
    db=registry_session;args,ids,prior_id,params=await historical_seed(db,amount,partial=partial)
    owner=await F.finalize_remaining_review(db,**args);await db.commit()
    assert owner.status=='FINALIZED' and owner.payment_status=='PENDING' and owner.paid_amount_paise==0
    _,loan,_,_=await state(db,ids)
    assert loan.outstanding_balance==Decimal(residual) and loan.installments_paid==2 and loan.status==status
    inst=await db.scalar(select(AdvanceLoanInstallment).where(AdvanceLoanInstallment.fnf_settlement_id==owner.id))
    assert inst.balance_after==Decimal(residual) and inst.emi_amount==Decimal(amount)/100
    assert await db.scalar(select(PayrollAuditLog.id).where(PayrollAuditLog.entity_id==owner.id,PayrollAuditLog.action=='FINALIZE')) is not None
    assert all(x.status=='CONSUMED' for x in await reservations(db,owner.id))
    with pytest.raises(ConflictException): await assert_loan_unowned(db,args['company_id'],loan)
    await R.reverse_review_settlement(db,**params);await db.commit()
    _,loan,_,_=await state(db,ids)
    assert loan.outstanding_balance==Decimal('750') and loan.installments_paid==1 and loan.status=='ACTIVE'
    old=await db.get(AdvanceLoanInstallment,prior_id,populate_existing=True)
    assert old.status=='DEDUCTED' and old.emi_amount==250 and old.balance_after==750
    await db.refresh(inst);assert inst.status=='REVERSED'
    assert len(await reversal_rows(db,args['fnf_id']))==4

@pytest.mark.asyncio
async def test_historical_stale_and_rollback(registry_session):
    db=registry_session;args,ids,prior_id,params=await historical_seed(db,12501,partial=True)
    await F.finalize_remaining_review(db,**args);await db.rollback()
    _,loan,_,_=await state(db,ids)
    assert loan.outstanding_balance==750 and not await reservations(db,args['fnf_id'])
    old=await db.get(AdvanceLoanInstallment,prior_id);old.balance_after=Decimal('749');await db.commit()
    with pytest.raises(HTTPException): await F.finalize_remaining_review(db,**args)
    assert not await reservations(db,args['fnf_id'])
    assert await db.scalar(select(PayrollAuditLog.id).where(PayrollAuditLog.entity_id==args['fnf_id'],PayrollAuditLog.action=='FINALIZE')) is None
