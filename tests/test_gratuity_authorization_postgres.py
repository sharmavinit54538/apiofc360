"""Real PostgreSQL review/authorization on canonical employee compensation.

No synthetic override of the finalization guard, no bank payout.
"""
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4
import pytest
from fastapi import HTTPException
from sqlalchemy import select, func
from app.models.employee import Employee
from app.models.fnf_gratuity_authorization import FnfGratuityAuthorization
from app.models.labour_codes_config import LabourCodesConfig
from app.models.payroll_models import FullAndFinalSettlement
from app.models.user import User, UserRole
from app.services.payroll.full_and_final_service import FullAndFinalService as F
from app.services.payroll.gratuity_authorization_service import authorize, current_authorization
from payroll_migrated_db import seed_payroll_actor
from test_financial_registry_postgres import registry_session
from test_payroll_lock_arrears_ot_parallel import _seed_net_edge_run

REFS=dict(service_ref='SYNTHETIC-SERVICE-1',wage_ref='SYNTHETIC-WAGE-1',policy_ref='SYNTHETIC-POLICY-1',attested=True)


async def reviewed(db, joining):
    company, emp, period, run=await _seed_net_edge_run(db,gross_paise=4800000)
    emp.joining_date=joining
    cid,eid,maker=company.id,emp.id,run.created_by
    actor=await seed_payroll_actor(db,cid)
    user=await db.get(User,actor);user.role=UserRole.FINANCE_ADMIN
    db.add(LabourCodesConfig(company_id=cid,effective_from=date(2025,11,21),gratuity_max_limit=Decimal('2000000.00')))
    fid=uuid4()
    owner=FullAndFinalSettlement(id=fid,company_id=cid,employee_id=eid,
        resignation_date=period.start_date,last_working_date=period.end_date,exit_type='resignation',
        reason='Synthetic entitlement integration',status='DRAFT',created_by=maker,
        notice_period_days_required=0,notice_period_days_served=0,payment_status='UNPAID')
    db.add(owner);await db.commit()
    await F.calculate_settlement(db,fid,user_id=maker,user_role='hr_admin',company_id=cid)
    await F.submit_for_review(db,fid,user_id=maker,user_role='hr_admin',company_id=cid)
    owner=await F.get_settlement(db,fid,company_id=cid)
    return owner,actor,maker


@pytest.mark.asyncio
async def test_entitlement_persists_idempotent_and_never_marks_paid(registry_session):
    db=registry_session;owner,actor,maker=await reviewed(db,date(2021,9,30))
    cid,fid=owner.company_id,owner.id
    review=owner.settlement_breakup['gratuity_validation']
    assert review['eligible_estimate'] is True and review['amount_paise']>0
    args=dict(company_id=cid,settlement_id=fid,actor_id=actor,
        approved_amount_paise=review['amount_paise'],verified_wage_paise=review['wage_basis_paise'],evidence=REFS)
    before=owner.net_payable_paise
    result=await authorize(db,**args)
    assert result['entitlement_authorized'] and not result['bank_payment_authorized']
    again=await authorize(db,**args)
    assert again['authorization_id']==result['authorization_id'] and again['already_authorized']
    owner=await F.get_settlement(db,fid,company_id=cid)
    row=await current_authorization(db,owner)
    assert row.actor_id==actor and row.amount_paise==review['amount_paise'] and row.evidence==REFS
    assert await db.scalar(select(func.count(FnfGratuityAuthorization.id)).where(FnfGratuityAuthorization.settlement_id==fid))==1
    assert owner.status=='UNDER_REVIEW' and owner.paid_amount_paise==0 and owner.net_payable_paise==before
    with pytest.raises(HTTPException) as exc: await F._require_reconciled_for_posting(db,owner)
    assert 'GRATUITY_VERIFIED_ENTITLEMENT_REQUIRED' not in exc.value.detail['blockers']
    assert 'FINAL_STATUTORY_AND_PAYMENT_DATE_RECONCILIATION_REQUIRED' in exc.value.detail['blockers']
    await F.calculate_settlement(db,fid,user_id=maker,user_role='hr_admin',company_id=cid)
    owner=await F.get_settlement(db,fid,company_id=cid)
    assert await current_authorization(db,owner) is None
    assert await db.scalar(select(func.count(FnfGratuityAuthorization.id)).where(FnfGratuityAuthorization.settlement_id==fid))==1


@pytest.mark.asyncio
async def test_ineligible_and_wrong_actor_no_authorization(registry_session):
    db=registry_session;owner,actor,maker=await reviewed(db,date(2021,10,30))
    cid,fid=owner.company_id,owner.id
    review=owner.settlement_breakup['gratuity_validation']
    args=dict(company_id=cid,settlement_id=fid,actor_id=actor,approved_amount_paise=1,verified_wage_paise=review['wage_basis_paise'],evidence=REFS)
    with pytest.raises(HTTPException) as exc: await authorize(db,**args)
    assert exc.value.detail['code']=='INELIGIBLE_TENURE'
    with pytest.raises(HTTPException) as exc: await authorize(db,**dict(args,actor_id=maker))
    assert exc.value.status_code==403
    with pytest.raises(HTTPException) as exc: await authorize(db,**dict(args,company_id=uuid4()))
    assert exc.value.status_code==404
    assert await db.scalar(select(func.count(FnfGratuityAuthorization.id)).where(FnfGratuityAuthorization.settlement_id==fid))==0
