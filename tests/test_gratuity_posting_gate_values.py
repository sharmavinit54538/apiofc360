from datetime import date
import pytest
from app.services.payroll.fnf_gratuity_values import gratuity_review, gratuity_posting_blockers

@pytest.mark.parametrize('start,end,event,eligible',[
    (date(2020,12,1),date(2025,12,1),None,True),
    (date(2021,1,1),date(2025,12,1),None,False),
    (date(2024,12,1),date(2026,12,1),'death',True),
    (date(2020,12,1),date(2026,6,2),None,True),
])
def test_tenure_gate(start,end,event,eligible):
    review=gratuity_review('50000','2000',start,end,exit_type=event,policy_cap='2000000',statutory_wage='52000')
    assert review['eligible_estimate'] is eligible
    if eligible:
        assert review['amount_paise'] > 0
        assert 'GRATUITY_VERIFIED_ENTITLEMENT_REQUIRED' in gratuity_posting_blockers(dict(gratuity_paise=review['amount_paise'],gratuity_validation=review))
    else:
        assert 'INELIGIBLE_TENURE' in review['reason_codes']

def test_cap_disclosure():
    review=gratuity_review('1000000','500000',date(1995,1,1),date(2026,1,1),policy_cap='2000000',statutory_wage='1500000')
    assert review['cap_applied'] and review['uncapped_amount_paise'] > 200000000
    assert review['amount_paise']==200000000 and 'CAP_APPLIED' in review['reason_codes']

@pytest.mark.parametrize('basic,da',[(None,'100'),('100',None),('0','0')])
def test_missing_wage(basic,da):
    review=gratuity_review(basic,da,date(2020,12,1),date(2026,12,1),policy_cap='2000000')
    assert 'MISSING_BASIC_DA' in review['reason_codes']
    assert gratuity_posting_blockers(dict(gratuity_paise=0,gratuity_validation=review))

def test_claimed_entitlement_cannot_bypass():
    assert gratuity_posting_blockers(dict(gratuity_paise=10000,gratuity_validation={'payout_authorized':True}))
