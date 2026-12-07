import pytest
from app.services.payroll.legacy_ytd_values import read_amount, validate_totals

@pytest.mark.parametrize('value,minor', [(True,True),(1.5,True),('1.5',True),('0.001',False),('NaN',False),('Infinity',True),('-1',True),('9223372036854775808',True)])
def test_invalid_amount(value,minor):
    with pytest.raises(ValueError): read_amount({'gross_paise' if minor else 'gross':value},'gross')

def test_exact_aliases_and_bigint():
    assert read_amount({'gross':'10.01','gross_paise':1001,'total':'10.010'},'gross','total')==1001
    assert read_amount({'gross_paise':'9223372036854775807'},'gross')==9223372036854775807
    assert read_amount({'gross':None},'gross',default=None) is None
    with pytest.raises(ValueError): read_amount({'gross':'10.01','gross_paise':1000},'gross')

@pytest.mark.parametrize('gross,deductions,net,statutory', [(100,10,91,[10]),(100,5,95,[10]),(100,101,0,[0])])
def test_bad_totals(gross,deductions,net,statutory):
    with pytest.raises(ValueError): validate_totals(gross,deductions,net,statutory)

def test_default_totals():
    assert validate_totals(10000,None,None,[100,200,300]) == (600,9400)
