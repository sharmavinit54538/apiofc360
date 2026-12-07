"""State PT regressions on actual calculation service. No database I/O."""
from datetime import date
from copy import deepcopy
from types import SimpleNamespace
import pytest
from app.services.payroll.statutory_service import StatutoryService as S

@pytest.mark.parametrize('wage,expected',[(0,0),(2000000,0),(2000001,10000),(3000000,10000),(3000001,14000),(5000000,14000),(5000001,17000),(10000000,17000),(10000001,20800)])
def test_wb_new(wage,expected):
    assert S.calculate_pt(wage,'WB',10,effective_date=date(2026,10,1))['pt_paise']==expected

@pytest.mark.parametrize('wage,expected',[(1000000,0),(1000001,11000),(1500000,11000),(1500001,13000),(2500000,13000),(2500001,15000),(4000000,15000),(4000001,20000)])
def test_wb_historical(wage,expected):
    assert S.calculate_pt(wage,'WB',9,effective_date=date(2026,9,30))['pt_paise']==expected

@pytest.mark.parametrize('state,on,gender,gross,expected',[
    ('MH',date(2023,3,1),'FEMALE',2000000,20000),('MH',date(2023,4,1),'FEMALE',2000000,0),
    ('MH',date(2026,2,1),'F',2500000,0),('MH',date(2026,2,1),'F',2500001,30000),
    ('MH',date(2026,1,1),'M',750000,0),('MH',date(2026,1,1),'M',750001,17500),
    ('MH',date(2026,1,1),'M',1000000,17500),('MH',date(2026,2,1),'M',1000001,30000),
    ('GJ',date(2026,12,1),'MALE',1200000,0),('GJ',date(2026,12,1),'MALE',1200001,20000),
    ('TS',date(2026,12,1),'MALE',1500000,0),('TS',date(2026,12,1),'MALE',1500001,15000),
    ('TS',date(2026,12,1),'MALE',2000000,15000),('TS',date(2026,12,1),'MALE',2000001,20000),
])
def test_existing_states(state,on,gender,gross,expected):
    assert S.calculate_pt(gross,state,on.month,gender=gender,effective_date=on)['pt_paise']==expected

@pytest.mark.parametrize('state,when,gender,wage,expected',[
    ('MH',date(2026,12,1),'FEMALE',2000000,0),('WB',date(2026,12,1),'MALE',2000000,0),
])
@pytest.mark.parametrize('seed_date',[date(2020,1,1),date(2026,11,1)])
def test_stale_seed(state,when,gender,wage,expected,seed_date):
    row=SimpleNamespace(pt_slabs_json=deepcopy(S.DEFAULT_STATE_RULES[state]['pt_slabs']),effective_from=seed_date,needs_ca_validation=False)
    before=deepcopy(vars(row))
    r=S.calculate_pt(wage,state,when.month,gender=gender,rule=row,effective_date=when)
    assert (r['pt_paise'],r['used_corrected_seed'],r['needs_ca_validation'])==(expected,True,True)
    assert vars(row)==before

@pytest.mark.parametrize('state',['MH','WB'])
def test_custom_preserved(state):
    row=SimpleNamespace(pt_slabs_json=[{'min_gross_paise':0,'max_gross_paise':None,'amount_paise':12300}],effective_from=date(2020,1,1))
    assert S.calculate_pt(2000000,state,12,rule=row,effective_date=date(2026,12,1))['pt_paise']==12300

@pytest.mark.parametrize('gender',[None,'','UNKNOWN','OTHER'])
def test_mh_missing_gender(gender):
    with pytest.raises(ValueError,match='gender classification'):
        S.calculate_pt(2000000,'MH',12,gender=gender,effective_date=date(2026,12,1))

@pytest.mark.parametrize('wage,amount',[(1500000,0),(1500100,18000),(2499999,18000),(2500000,20800),(4000000,20800)])
def test_assam(wage,amount):
    assert S.calculate_pt(wage,'Assam',4,effective_date=date(2025,4,2))['pt_paise']==amount

def test_assam_fractional_and_historical():
    with pytest.raises(ValueError,match='fractional'):
        S.calculate_pt(1500001,'AS',5,effective_date=date(2025,5,1))
    with pytest.raises(ValueError,match='rules missing'):
        S.calculate_pt(2000000,'AS',4,effective_date=date(2025,4,1))

@pytest.mark.parametrize('state',['OD','OR','Odisha','Orissa'])
def test_odisha_repeal(state):
    assert S.calculate_pt(5000000,state,4,effective_date=date(2026,4,1))['pt_paise']==0
    with pytest.raises(ValueError,match='rules missing'):
        S.calculate_pt(5000000,state,3,effective_date=date(2026,3,31))

def test_odisha_conflicting_rule():
    with pytest.raises(ValueError,match='repealed'):
        S.calculate_pt(5000000,'OD',4,effective_date=date(2026,4,1),pt_slabs=[{'amount_paise':20000}])

@pytest.mark.parametrize('state',['AS','OD'])
def test_new_pt_states_do_not_invent_lwf(state):
    with pytest.raises(ValueError,match='LWF rules missing'):
        S.calculate_lwf(4000000,state,12,effective_date=date(2026,12,1))

@pytest.mark.parametrize('annual,total',[(22500000,0),(22500001,150000),(30000000,150000),(30000001,200000),(40000000,200000),(40000001,250000)])
def test_mp_annual_schedule(annual,total):
    months=[date(2025,m,1) for m in range(4,13)]+[date(2026,m,1) for m in range(1,4)]
    assert sum(S.calculate_pt(2000000,'MP',d.month,effective_date=d,annual_salary_paise=annual)['pt_paise'] for d in months)==total

@pytest.mark.parametrize('state,match',[('TN','municipality'),('MP','annual_salary_paise')])
def test_unsafe_legacy_default_blocked(state,match):
    with pytest.raises(ValueError,match=match):
        S.calculate_pt(5000000,state,12,effective_date=date(2026,12,1))
    row=SimpleNamespace(pt_slabs_json=deepcopy(S.DEFAULT_STATE_RULES[state]['pt_slabs']))
    with pytest.raises(ValueError,match=match):
        S.calculate_pt(5000000,state,12,rule=row,effective_date=date(2026,12,1))

@pytest.mark.parametrize('month',[0,13])
def test_invalid_month(month):
    with pytest.raises(ValueError,match='month'):
        S.calculate_pt(2000000,'WB',month,effective_date=date(2026,12,1))

def test_wb_full_year_new_top_band():
    assert sum(S.calculate_pt(10000001,'WB',m,effective_date=date(2027,m,1))['pt_paise'] for m in range(1,13))==249600
