from datetime import date
from decimal import Decimal
import pytest
from app.services.payroll.fnf_gratuity_values import gratuity_review

START=date(2020,12,1)


def review(end, **kw):
    return gratuity_review(Decimal('50000'),Decimal('2000'),START,end,policy_cap=Decimal('2000000'),**kw)


def test_exactly_five_years():
    r=review(date(2025,12,1),statutory_wage=Decimal('52000'))
    assert r['eligible_estimate'] is True and r['amount_paise']==15000000 and not r['payout_authorized']


def test_under_five_years_has_reason():
    r=review(date(2025,11,30))
    assert r['eligible_estimate'] is False and r['amount_paise']==0 and 'GRATUITY_MINIMUM_SERVICE_NOT_MET' in r['reason_codes']


def test_death_prorata_no_five_year_minimum():
    r=review(date(2023,12,1),exit_type='death')
    assert r['eligible_estimate'] is True and r['amount_paise']==9000000
    assert 'GRATUITY_BENEFICIARY_REVIEW_REQUIRED' in r['reason_codes']
    r=gratuity_review('50000','2000',date(2025,12,1),date(2026,6,1),exit_type='death')
    assert r['eligible_estimate'] is True and r['amount_paise']>0 and not r['payout_authorized']


def test_cap_enhanced_policy_separate():
    r=gratuity_review('1000000','500000',date(1995,1,1),date(2026,1,1),policy_cap='2500000')
    assert r['amount_paise']==200000000 and r['ex_gratia_review_required']


def test_more_than_six_months_rounds_up():
    assert review(date(2026,6,1))['amount_paise']==15000000
    assert review(date(2026,6,2))['amount_paise']==18000000


def test_missing_da_evidence():
    r=gratuity_review('50000',None,START,date(2026,12,1))
    assert r['eligible_estimate'] is None and 'GRATUITY_WAGE_EVIDENCE_REQUIRED' in r['reason_codes']


def test_new_wage_basis_requires_review_or_verified_value():
    assert 'GRATUITY_LAST_DRAWN_STATUTORY_WAGES_REQUIRE_REVIEW' in review(date(2026,12,1))['reason_codes']
    assert review(date(2026,12,1),statutory_wage='60000')['amount_paise']==20769231
