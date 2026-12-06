from decimal import Decimal
from types import SimpleNamespace as NS
import uuid
import pytest
from app.services.payroll.fnf_remaining_source_evidence import leave_evidence, loan_evidence
from app.services.payroll.fnf_remaining_posting_values import leave_delta, loan_delta


def balance(**kw):
    return NS(**(dict(allocated_days=Decimal('20'), carried_forward_days=Decimal('2'),
        used_days=Decimal('8.25'), encashed_days=Decimal('1'), balance_days=None,
        encashable_days=Decimal('5.25'), encashable=True, year=2026, leave_type='EL',
        encashment_base='BASIC', encashment_divisor=30)|kw))


def evidence(row):
    return dict(leave_evidence(row), basis=row.encashment_base, divisor=row.encashment_divisor)


@pytest.mark.parametrize('authoritative', [None, Decimal('7.50')])
def test_exact_leave_posting_separates_usage(authoritative):
    row=balance(balance_days=authoritative)
    delta=leave_delta(row,evidence(row),52500,300000)
    assert delta['encashed_days']==Decimal('6.25')
    assert delta['encashable_days']==0
    for key,value in delta.items(): setattr(row,key,value)
    assert row.used_days==Decimal('8.25')
    assert Decimal(leave_evidence(row)['remaining_days'])==(Decimal('7.50') if authoritative is None else Decimal('2.25'))


@pytest.mark.parametrize('patch', [{'encashable':False},{'year':None},{'encashment_divisor':29},{'encashable_days':Decimal('0')},{'encashable_days':Decimal('1.001')}])
def test_invalid_leave_rejected(patch):
    row=balance(**patch)
    with pytest.raises(ValueError): leave_delta(row,evidence(row),52500,300000)


def test_stale_leave_or_amount_rejected():
    row=balance(); snap=evidence(row); row.used_days+=1
    with pytest.raises(ValueError): leave_delta(row,snap,52500,300000)
    with pytest.raises(ValueError): leave_delta(row,evidence(row),52501,300000)


def loan(**kw):
    return NS(**(dict(principal_amount=Decimal('1000'),outstanding_balance=Decimal('1000'),
        emi_amount=Decimal('250'),installments_paid=0,total_installments=4,loan_type='LOAN',
        status='ACTIVE',approved_by=uuid.uuid4())|kw))


def test_first_full_loan_recovery():
    row=loan(); delta=loan_delta(row,[],loan_evidence(row,[]),100000)
    assert delta=={'outstanding_balance':Decimal('0.00'),'installments_paid':1,'status':'CLOSED'}
    assert row.outstanding_balance==1000


@pytest.mark.parametrize('patch,amount',[({},99999),({'approved_by':None},100000),({'status':'CLOSED'},100000),({'installments_paid':1},100000),({'total_installments':0},100000)])
def test_invalid_loan_rejected(patch,amount):
    row=loan(**patch)
    with pytest.raises(ValueError): loan_delta(row,[],loan_evidence(row,[]),amount)
