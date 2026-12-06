"""Direct legacy service regression, synthetic disposable PostgreSQL only."""
import uuid
from decimal import Decimal
import pytest
from fastapi import HTTPException
from app.models.payroll import BonusAward, ReimbursementClaim, PayCycle
from app.repositories.payroll_repository import PayrollRepository
from app.services.payroll_service import PayrollService
from app.services.payroll.fnf_remaining_posting_service import FnfRemainingPostingService as P
from app.services.payroll.legacy_award_guard import guarded_cycle_award_totals
from test_financial_registry_postgres import registry_session
from test_fnf_remaining_posting_postgres import seed, finish, verify_posted


def service(db):
    # Exercise real database methods without constructing the unrelated LLM client.
    svc=PayrollService.__new__(PayrollService)
    svc.db=db; svc.repo=PayrollRepository(db)
    return svc


@pytest.mark.asyncio
@pytest.mark.parametrize('method,index', [('approve_bonus_award',2),('reject_bonus_award',2),
    ('approve_reimbursement',3),('reject_reimbursement',3)])
async def test_direct_legacy_owned_source_rejected(registry_session,method,index):
    db=registry_session; args,ids=await seed(db)
    async with P.posting_transaction(db,**args) as owner: finish(owner,args['actor_id'])
    await db.commit()
    with pytest.raises(HTTPException) as err:
        await getattr(service(db),method)(ids[index],args['actor_id'],'finance_admin','review',company_id=args['company_id'])
    assert err.value.status_code==409 and err.value.detail['code']=='FINANCIAL_SOURCE_OWNED'
    await db.rollback(); await verify_posted(db,args,ids)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['missing_tenant','wrong_tenant','role_mismatch'])
async def test_direct_legacy_actor_scope(registry_session,case):
    db=registry_session;args,ids=await seed(db)
    company_id=None if case=='missing_tenant' else uuid.uuid4() if case=='wrong_tenant' else args['company_id']
    role='org_owner' if case=='role_mismatch' else 'finance_admin'
    with pytest.raises(HTTPException) as err:
        await service(db).reject_reimbursement(ids[3],args['actor_id'],role,'review',company_id=company_id)
    assert err.value.status_code==403
    await db.rollback()
    assert (await db.get(ReimbursementClaim,ids[3],populate_existing=True)).status=='APPROVED'


@pytest.mark.asyncio
async def test_direct_legacy_unowned_claim_can_approve(registry_session):
    db=registry_session;args,ids=await seed(db)
    claim=await db.get(ReimbursementClaim,ids[3]);claim.status='SUBMITTED';await db.commit()
    result=await service(db).approve_reimbursement(ids[3],args['actor_id'],'finance_admin','review',company_id=args['company_id'])
    assert result.status=='APPROVED' and result.approved_by==args['actor_id']


@pytest.mark.asyncio
async def test_cycle_reader_rejects_unscoped_tenant(registry_session):
    with pytest.raises(HTTPException) as err:
        await guarded_cycle_award_totals(registry_session,company_id=None,cycle_id=uuid.uuid4(),
            employee_ids=[],model=BonusAward,kind='BONUS_AWARD')
    assert err.value.status_code==403


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['valid_bonus','valid_claim','registered_bonus','claim_payment'])
async def test_queued_cycle_sources(registry_session, case):
    db=registry_session;args,ids=await seed(db)
    if case=='registered_bonus':
        async with P.posting_transaction(db,**args) as owner: finish(owner,args['actor_id'])
        await db.commit()
    model=BonusAward if case in {'valid_bonus','registered_bonus'} else ReimbursementClaim
    kind='BONUS_AWARD' if model is BonusAward else 'REIMBURSEMENT_CLAIM'
    row=await db.get(model,ids[2 if model is BonusAward else 3],populate_existing=True)
    cycle=PayCycle(id=uuid.uuid4(),company_id=args['company_id'],name='Synthetic queued source review',period_month=10,period_year=2026)
    db.add(cycle); await db.flush()
    row.pay_cycle_id=cycle.id;row.status='QUEUED'
    if case=='claim_payment': row.payment_reference='synthetic-reference'
    # The registered case deliberately simulates stale status/cycle data.
    await db.commit()
    kwargs=dict(company_id=args['company_id'],cycle_id=cycle.id,employee_ids=[row.employee_id],model=model,kind=kind)
    if case.startswith('valid'):
        totals=await guarded_cycle_award_totals(db,**kwargs)
        assert totals=={row.employee_id:Decimal('2000') if model is BonusAward else Decimal('123.45')}
    else:
        with pytest.raises(HTTPException) as err:
            await guarded_cycle_award_totals(db,**kwargs)
        assert err.value.status_code==409
        await db.rollback()
