"""Pure review evidence checks; no DB or payment calls."""
from decimal import Decimal
from types import SimpleNamespace as NS
import uuid

import pytest

from app.services.payroll.fnf_remaining_source_evidence import (
    exact_paise, leave_evidence, loan_evidence, award_hold,
)


def balance(**kw):
    data = dict(allocated_days=Decimal('20'), carried_forward_days=Decimal('2'),
                used_days=Decimal('8.25'), balance_days=None, encashable_days=Decimal('10.50'),
                encashable=True, year=2026, leave_type='EL', encashment_base='BASIC', encashment_divisor=30)
    return NS(**(data | kw))


def loan(**kw):
    data = dict(principal_amount=Decimal('1000'), outstanding_balance=Decimal('750'),
                emi_amount=Decimal('250'), loan_type='LOAN', installments_paid=1,
                total_installments=4, approved_by=uuid.uuid4())
    return NS(**(data | kw))


def installment(**kw):
    data = dict(id=uuid.uuid4(), period_year=2026, period_month=8,
                emi_amount=Decimal('250'), balance_after=Decimal('750'), status='DEDUCTED', pay_cycle_id=None)
    return NS(**(data | kw))


def award(**kw):
    return NS(**(dict(status='APPROVED', pay_cycle_id=None, approved_by=uuid.uuid4(),
                      approved_at='2026-09-01', paid_at=None, paid_by=None,
                      payment_reference=None, payment_method=None) | kw))


@pytest.mark.parametrize('value', [True, 1.5, None, 'NaN', 'Infinity', '-1', '0.001', '92233720368547758.08'])
def test_invalid_money_rejected(value):
    with pytest.raises(ValueError):
        exact_paise(value, 'money')


def test_exact_money():
    assert exact_paise(Decimal('99.01'), 'money') == 9901


def test_leave_cap_and_authoritative_balance():
    evidence = leave_evidence(balance())
    assert evidence['remaining_days'] == '13.75'
    assert evidence['candidate_days'] == '10.50'
    assert leave_evidence(balance(balance_days=Decimal('3.25')))['candidate_days'] == '3.25'


@pytest.mark.parametrize('patch', [{'used_days': Decimal('23')}, {'balance_days': Decimal('-1')},
                                    {'encashable_days': Decimal('-1')}])
def test_invalid_leave_ledger_rejected(patch):
    with pytest.raises(ValueError):
        leave_evidence(balance(**patch))


def test_loan_history_reconciles_without_payment_claim():
    result = loan_evidence(loan(), [installment()])
    assert result['outstanding_paise'] == 75000
    assert result['deducted_paise'] == 25000
    assert result['issues'] == []
    assert result['payment_verified'] is False


@pytest.mark.parametrize('rows,available,expected', [
    ([], True, 'LOAN_HISTORY_DOES_NOT_RECONCILE'),
    ([], False, 'LOAN_INSTALLMENT_HISTORY_UNAVAILABLE'),
    ([installment(balance_after=Decimal('700'))], True, 'LOAN_INSTALLMENT_BALANCE_MISMATCH'),
    ([installment(status='PENDING')], True, 'LOAN_INSTALLMENT_STATUS_REQUIRES_REVIEW'),
    ([installment(), installment()], True, 'INVALID_LOAN_INSTALLMENT_PERIOD'),
])
def test_loan_history_requires_review(rows, available, expected):
    assert expected in loan_evidence(loan(), rows, history_available=available)['issues']


@pytest.mark.parametrize('patch,aliases,reimb,expected', [
    ({}, False, False, None),
    ({}, True, False, 'DERIVED_SOURCE_PROVENANCE_REQUIRED'),
    ({'status': 'QUEUED'}, False, False, 'PAY_CYCLE_OWNERSHIP_REQUIRES_REVIEW'),
    ({'pay_cycle_id': uuid.uuid4()}, False, False, 'PAY_CYCLE_OWNERSHIP_REQUIRES_REVIEW'),
    ({'approved_by': None}, False, False, 'APPROVAL_EVIDENCE_MISSING'),
    ({'payment_reference': 'UTR-example'}, False, True, 'CLAIM_PAYMENT_EVIDENCE_REQUIRES_REVIEW'),
    ({'paid_at': '2026-09-01'}, False, True, 'CLAIM_PAYMENT_EVIDENCE_REQUIRES_REVIEW'),
    ({'status': 'PAYROLL_APPROVED'}, False, True, 'PAY_CYCLE_OWNERSHIP_REQUIRES_REVIEW'),
])
def test_award_hold(patch, aliases, reimb, expected):
    assert award_hold(award(**patch), aliases_present=aliases, reimbursement=reimb) == expected
