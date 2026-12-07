"""Golden cases for the salary schedule and annual LWF rates, not establishment eligibility."""
from datetime import date
from types import SimpleNamespace
import pytest
from app.services.payroll.statutory_service import StatutoryService as S

@pytest.mark.parametrize('on,amount,expected', [
    (date(2023,3,1),1500000,20000),
    (date(2023,4,1),1500000,0),
    (date(2023,4,1),2499999,0),
    (date(2023,4,1),2500000,20000),
    (date(2025,2,1),2500000,20000),
    (date(2026,2,1),2499999,0),
    (date(2026,2,1),2500000,30000),
    (date(2026,3,1),2500001,20000),
])
def test_ka_pt(on,amount,expected):
    assert S.calculate_pt(amount,'KA',on.month,effective_date=on)['pt_paise']==expected

@pytest.mark.parametrize('on,expected',[(date(2024,12,1),(2000,4000)),(date(2025,12,1),(5000,10000)),(date(2026,12,1),(5000,10000)),(date(2026,6,1),(0,0))])
def test_ka_lwf(on,expected):
    r=S.calculate_lwf(3000000,'KA',on.month,effective_date=on)
    assert (r['employee_lwf_paise'],r['employer_lwf_paise'])==expected

def legacy_rule():
    return SimpleNamespace(effective_from=date(2020,1,1),pt_slabs_json=S.DEFAULT_STATE_RULES['KA']['pt_slabs'],lwf_employee_paise=2000,lwf_employer_paise=4000,lwf_frequency='ANNUAL',lwf_applicable_months=[12],needs_ca_validation=False)

def test_stale_seed_corrected_without_mutation():
    row=legacy_rule(); before=dict(vars(row))
    r=S.calculate_pt(2500000,'KA',2,rule=row,effective_date=date(2026,2,1))
    assert (r['pt_paise'],r['used_corrected_seed'],r['needs_ca_validation'])==(30000,True,True)
    r=S.calculate_lwf(2500000,'KA',12,rule=row,effective_date=date(2026,12,1))
    assert (r['employee_lwf_paise'],r['employer_lwf_paise'],r['used_corrected_seed'])==(5000,10000,True)
    assert vars(row)==before

def test_custom_schedule_preserved():
    row=legacy_rule(); row.pt_slabs_json=[dict(min_gross_paise=0,max_gross_paise=None,amount_paise=11100)]; row.lwf_employee_paise=7000; row.lwf_employer_paise=14000
    assert S.calculate_pt(2500000,'KA',2,rule=row,effective_date=date(2026,2,1))['pt_paise']==11100
    assert S.calculate_lwf(2500000,'KA',12,rule=row,effective_date=date(2026,12,1))['employee_lwf_paise']==7000

def test_empty_lwf_schedule_not_charged():
    row=legacy_rule(); row.lwf_applicable_months=[]
    assert S.calculate_lwf(2500000,'KA',12,rule=row,effective_date=date(2026,12,1))['employee_lwf_paise']==0

def test_explicit_pt_slabs_preserved():
    r=S.calculate_pt(2500000,'KA',2,rule=legacy_rule(),pt_slabs=[],effective_date=date(2026,2,1))
    assert r['pt_paise']==0 and not r['used_corrected_seed']

def test_old_row_historical_period():
    row=legacy_rule()
    assert S.calculate_pt(1500000,'KA',2,rule=row,effective_date=date(2023,2,1))['pt_paise']==20000
    assert S.calculate_lwf(2500000,'KA',12,rule=row,effective_date=date(2024,12,1))['employee_lwf_paise']==2000

def test_annual_pt_total():
    dates=[date(2025,m,1) for m in range(4,13)]+[date(2026,m,1) for m in range(1,4)]
    assert sum(S.calculate_pt(2500000,'KA',d.month,effective_date=d)['pt_paise'] for d in dates)==250000

@pytest.mark.parametrize('on,pf_wage,lwf',[(date(2024,12,1),1500000,2000),(date(2026,12,1),2500000,5000)])
def test_simulation_forwards_effective_date(on,pf_wage,lwf):
    r=S.simulate_statutory_calculation(basic_monthly_paise=3000000,state='KA',month=12,effective_date=on)['deductions']
    assert r['employee_pf']['pf_wage_paise']==pf_wage
    assert r['labour_welfare_fund']['employee_lwf_paise']==lwf
    assert r['tds']['financial_year']==S.financial_year_for_salary_payment(on)

@pytest.mark.parametrize('method', [S.calculate_pt, S.calculate_lwf])
def test_unknown_jurisdiction_still_fails_closed(method):
    with pytest.raises(ValueError, match='rules missing'):
        method(3000000, 'UNKNOWN_JURISDICTION', 12, effective_date=date(2026,12,1))


def test_unknown_jurisdiction_explicit_rules_preserved():
    row=SimpleNamespace(pt_slabs_json=[dict(min_gross_paise=0,max_gross_paise=None,amount_paise=12300)],lwf_employee_paise=100,lwf_employer_paise=200,lwf_frequency='ANNUAL',lwf_applicable_months=[12])
    assert S.calculate_pt(3000000,'UNKNOWN_JURISDICTION',12,rule=row,effective_date=date(2026,12,1))['pt_paise']==12300
    assert S.calculate_lwf(3000000,'UNKNOWN_JURISDICTION',12,rule=row,effective_date=date(2026,12,1))['employee_lwf_paise']==100


def test_payroll_run_passes_period_date_to_lwf():
    import ast
    from pathlib import Path
    tree=ast.parse((Path(__file__).resolve().parents[1]/'app/services/payroll/run_service.py').read_text(encoding='utf-8'))
    calls=[n for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute) and n.func.attr=='calculate_lwf']
    assert calls
    assert all(any(k.arg=='effective_date' and isinstance(k.value,ast.Name) and k.value.id=='period_start' for k in n.keywords) for n in calls)
