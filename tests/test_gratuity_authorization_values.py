from datetime import date, datetime, timezone
from types import SimpleNamespace
from uuid import uuid4
import pytest
from fastapi import HTTPException
from app.services.payroll.fnf_gratuity_values import gratuity_review
from app.services.payroll.gratuity_authorization_service import validate_attestation, snapshot_hash

REFS=dict(service_ref='SERVICE-1',wage_ref='WAGE-1',policy_ref='POLICY-1',attested=True)


def quote(start=date(2021,9,30),end=date(2026,9,30),event=None,basic='50000',da='2000',cap='2000000'):
    review=gratuity_review(basic,da,start,end,exit_type=event,policy_cap=cap)
    return {'gratuity_validation':review,'gratuity_paise':review['amount_paise'],'exit_id':str(uuid4()) if event else None}


def check(br, refs=REFS, **overrides):
    args=dict(approved_amount_paise=br['gratuity_paise'],verified_wage_paise=br['gratuity_validation']['wage_basis_paise'],evidence=refs)
    return validate_attestation(br,**dict(args,**overrides))


@pytest.mark.parametrize('start,end,event,eligible',[
    (date(2021,9,30),date(2026,9,30),None,True),
    (date(2021,10,30),date(2026,9,30),None,False),
    (date(2024,9,30),date(2026,9,30),'death',True),
    (date(2021,3,29),date(2026,9,30),None,True),
])
def test_entitlement_authorization(start,end,event,eligible):
    br=quote(start,end,event)
    refs=dict(REFS,event_ref='DEATH-1',beneficiary_ref='BENEFICIARY-1') if event else REFS
    if eligible: assert check(br,refs)['attested'] is True
    else:
        with pytest.raises(HTTPException) as err: check(br,refs)
        assert err.value.detail['code']=='INELIGIBLE_TENURE'


def test_ceiling_and_exact_wage():
    br=quote(date(1995,1,1),date(2026,9,30),basic='1000000',da='500000')
    assert br['gratuity_paise']==200000000 and br['gratuity_validation']['uncapped_amount_paise']>200000000
    assert check(br)['attested']
    with pytest.raises(HTTPException) as err: check(br,verified_wage_paise=150000001)
    assert err.value.detail['code']=='GRATUITY_WAGE_RECALCULATION_REQUIRED'


@pytest.mark.parametrize('kwargs,code',[
    ({'basic':None},'MISSING_BASIC_DA'),({'da':None},'MISSING_BASIC_DA'),({'basic':'0','da':'0'},'MISSING_BASIC_DA'),
    ({'cap':None},'GRATUITY_CAP_CONFIGURATION_REVIEW_REQUIRED'),({'cap':'1000000'},'GRATUITY_CAP_CONFIGURATION_REVIEW_REQUIRED'),
])
def test_incomplete_evidence_or_policy(kwargs,code):
    with pytest.raises(HTTPException) as err: check(quote(**kwargs))
    assert err.value.detail['code']==code


@pytest.mark.parametrize('override,code',[
    ({'approved_amount_paise':1},'GRATUITY_AMOUNT_MISMATCH'),
    ({'verified_wage_paise':1},'GRATUITY_WAGE_RECALCULATION_REQUIRED'),
    ({'evidence':dict(REFS,attested=False)},'GRATUITY_ATTESTATION_REQUIRED'),
    ({'evidence':dict(REFS,wage_ref='')},'GRATUITY_EVIDENCE_REQUIRED'),
])
def test_mismatched_review(override,code):
    br=quote();args=dict(approved_amount_paise=br['gratuity_paise'],verified_wage_paise=5200000,evidence=REFS)
    with pytest.raises(HTTPException) as err: validate_attestation(br,**dict(args,**override))
    assert err.value.detail['code']==code


def test_death_requires_beneficiary_evidence_and_linked_exit():
    br=quote(date(2024,9,30),date(2026,9,30),'death')
    with pytest.raises(HTTPException) as err: check(br,dict(REFS,event_ref='EVENT-1'))
    assert err.value.detail['code']=='GRATUITY_EVIDENCE_REQUIRED'
    br['exit_id']=None
    with pytest.raises(HTTPException) as err: check(br,dict(REFS,event_ref='EVENT-1',beneficiary_ref='BEN-1'))
    assert err.value.detail['code']=='GRATUITY_EXIT_EVIDENCE_REQUIRED'


def test_snapshot_binds_review_generation_and_amount():
    settlement=SimpleNamespace(id=uuid4(),company_id=uuid4(),employee_id=uuid4(),
        reviewed_at=datetime(2026,12,6,tzinfo=timezone.utc),settlement_breakup=quote())
    original=snapshot_hash(settlement)
    settlement.settlement_breakup['gratuity_paise']+=1
    assert snapshot_hash(settlement)!=original
    settlement.settlement_breakup['gratuity_paise']-=1
    assert snapshot_hash(settlement)==original
    settlement.reviewed_at=None
    with pytest.raises(HTTPException): snapshot_hash(settlement)
