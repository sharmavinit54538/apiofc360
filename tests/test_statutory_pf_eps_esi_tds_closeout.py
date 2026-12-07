"""Focused calculation regressions; no database or external calls."""
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import ast
import pytest
from app.services.payroll.statutory_service import StatutoryService as S

@pytest.mark.parametrize('on,wages,cap,employee,pension',[
    (date(2026,9,16),1500000,1500000,180000,125000),
    (date(2026,9,16),2500000,1500000,180000,125000),
    (date(2026,9,17),1500000,1500000,180000,125000),
    (date(2026,9,17),2500000,2500000,300000,208300),
    (date(2026,12,1),2500001,2500000,300000,208300),
])
def test_existing_member_pf_ceiling(on,wages,cap,employee,pension):
    r=S.calculate_pf(wages,as_of_date=on,pf_membership_active=True,is_pf_eligible=True)
    assert (r['pf_wage_paise'],r['employee_pf_paise'],r['employer_eps_paise'])==(cap,employee,pension)
    assert r['total_employer_pf_paise']==r['employer_epf_paise']+pension

@pytest.mark.parametrize('wage,base',[(1500000,1500000),(2000000,1733333),(3000000,1966667)])
def test_existing_member_september_transition(wage,base):
    r=S.calculate_pf(wage,period_start_date=date(2026,9,1),period_end_date=date(2026,9,30))
    assert r['pf_wage_paise']==r['eps_wage_paise']==base

@pytest.mark.parametrize('flags',[{'is_pf_eligible':False},{'pf_membership_active':False}])
def test_explicit_pf_inactive_flags(flags):
    assert S.calculate_pf(3000000,as_of_date=date(2026,12,1),**flags)['total_pf_liability_paise']==0

@pytest.mark.parametrize('flags',[{'eps_membership_active':False},{'age':58},{'age':65}])
def test_eps_inactive(flags):
    r=S.calculate_pf(3000000,as_of_date=date(2026,12,1),**flags)
    assert r['employer_eps_paise']==r['eps_wage_paise']==0
    assert r['employer_epf_paise']==300000

def test_inconsistent_eps_higher_wage_rejected():
    with pytest.raises(ValueError,match='EPS pensionable wages exceed EPF'):
        S.calculate_pf(3000000,as_of_date=date(2026,12,1),eps_higher_wage_opted=True)

def test_epf_and_eps_opt_ins_independent():
    r=S.calculate_pf(3000000,as_of_date=date(2026,12,1),pf_higher_wage_opted=True)
    assert (r['pf_wage_paise'],r['eps_wage_paise'])==(3000000,2500000)
    r=S.calculate_pf(3000000,as_of_date=date(2026,12,1),pf_higher_wage_opted=True,eps_higher_wage_opted=True)
    assert (r['pf_wage_paise'],r['eps_wage_paise'])==(3000000,3000000)

@pytest.mark.parametrize('on',[date(2025,12,1),date(2026,5,8),date(2026,11,20),date(2026,11,21),date(2026,12,1)])
@pytest.mark.parametrize('rated,exempt',[(457599,True),(457600,True),(457601,False)])
def test_esi_daily_exemption_boundary(on,rated,exempt):
    r=S.calculate_esi(rated,full_monthly_time_rate_wage_paise=rated,as_of_date=on)
    assert r['employee_share_exempt'] is exempt
    assert r['employee_esi_paise']==(0 if exempt else 3500)
    assert r['employer_esi_paise']==14900
    assert not r['employee_share_exemption_review_required']

def test_esi_lop_not_confused_with_full_month_wage():
    r=S.calculate_esi(300000,full_monthly_time_rate_wage_paise=1200000,as_of_date=date(2026,12,1))
    assert r['employee_esi_paise']==2300 and not r['employee_share_exempt']

def test_esi_unknown_basis_requires_review():
    r=S.calculate_esi(300000,as_of_date=date(2026,12,1))
    assert r['employee_share_exemption_review_required'] and not r['employee_share_exempt']

@pytest.mark.parametrize('wage',[-1,True,1.5,'457600'])
def test_esi_invalid_rated_wage(wage):
    with pytest.raises(ValueError): S.calculate_esi(300000,full_monthly_time_rate_wage_paise=wage)

def test_esi_exempt_still_has_employer_share():
    r=S.calculate_esi(228800,full_monthly_time_rate_wage_paise=457600,as_of_date=date(2026,12,1))
    assert r['employee_esi_paise']==0 and r['employer_esi_paise']==7500
    assert r['total_esi_liability_paise']==7500

def test_esi_zero_not_exempt():
    r=S.calculate_esi(0,full_monthly_time_rate_wage_paise=457600,as_of_date=date(2026,12,1))
    assert r['total_esi_liability_paise']==0 and not r['employee_share_exempt']

def test_esi_new_notification_tag():
    assert S.calculate_esi(400000,full_monthly_time_rate_wage_paise=400000,as_of_date=date(2026,11,21))['employee_share_exemption_rule']=='SO_6338E_2026_RULE_52'

def test_esi_report_uses_new_posted_amounts():
    ps=SimpleNamespace(employee_esi=Decimal('0'),employer_esi=Decimal('149'))
    calc={'employee_esi_paise':3500,'employer_esi_paise':14900}
    assert S._esi_report_amounts(ps,calc,{'esi_employee_share_exempt':True})==(0,14900)
    assert S._esi_report_amounts(ps,calc,None)==(3500,14900)

@pytest.mark.parametrize('fy,gross,expected',[
    ('2023-2024',80000000,3120000),
    ('2024-2025',82500000,2600000),
    ('2025-2026',127500000,0),
    ('2026-2027',127500000,0),
    ('2026-2027',128500000,1040000),
])
def test_new_regime_salary_golden(fy,gross,expected):
    assert S.calculate_tds(gross,'NEW',financial_year=fy)['annual_tax_paise']==expected

def test_old_regime_no_rebate_marginal_relief():
    r=S.calculate_tds(55100000,'OLD',financial_year='2026-2027')
    assert r['taxable_income_paise']==50100000
    assert r['marginal_relief_paise']==0 and r['annual_tax_paise']==1320800

@pytest.mark.parametrize('on,year',[(date(2026,3,31),'2025-2026'),(date(2026,4,1),'2026-2027')])
def test_payment_date_boundary(on,year):
    assert S.financial_year_for_salary_payment(on)==year

def test_payroll_passes_full_wage_and_snapshot():
    tree=ast.parse((Path(__file__).resolve().parents[1]/'app/services/payroll/run_service.py').read_text(encoding='utf-8'))
    calls=[x for x in ast.walk(tree) if isinstance(x,ast.Call) and isinstance(x.func,ast.Attribute) and x.func.attr=='calculate_esi']
    assert calls and all(any(k.arg=='full_monthly_time_rate_wage_paise' for k in x.keywords) for x in calls)
    assert any(isinstance(n,ast.Constant) and n.value=='esi_employee_share_exempt' for n in ast.walk(tree))
