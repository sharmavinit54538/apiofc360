from decimal import Decimal
import pytest
from app.services.payroll.leave_reconciliation_values import compare, days

P = {'total_days':'20','used_days':'2'}
B = {'year':2026,'allocated_days':'20','used_days':'2','carried_forward_days':'0','encashed_days':'0','balance_days':'18'}


def test_match():
    assert compare([P],[B]) == {'ledger_a_balance':'18.00','ledger_b_balance':'18.00','delta':'0.00','status':'MATCH','can_correct':False}


def test_mismatched_stale_explicit_balance():
    result=compare([P],[dict(B,balance_days='17.25')])
    assert result['status']=='MISMATCH' and result['delta']=='0.75' and result['can_correct']


@pytest.mark.parametrize('p,b', [([], [B]),([P],[])])
def test_missing(p,b):
    result=compare(p,b)
    assert result['status']=='MISSING_LEDGER' and result['delta'] is None and not result['can_correct']


@pytest.mark.parametrize('patch', [{'carried_forward_days':'1'},{'encashed_days':'1'},{'year':None},{'allocated_days':'19'},{'used_days':'3'}])
def test_independent_ledger_not_correctable(patch):
    assert not compare([P],[dict(B,balance_days='16',**patch)])['can_correct']


def test_duplicate_ledger_is_ambiguous():
    assert compare([P,P],[B])['status']=='AMBIGUOUS_LEDGER'


@pytest.mark.parametrize('value',[True,1.0,None,'NaN','Infinity','-1','0.001'])
def test_invalid_values(value):
    with pytest.raises(ValueError): days(value)
