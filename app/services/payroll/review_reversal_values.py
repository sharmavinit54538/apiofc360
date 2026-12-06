"""Canonical reversible row images for the disposable review adapter."""
from decimal import Decimal
from datetime import date, datetime
from uuid import UUID

DECIMAL_FIELDS = {'encashed_days', 'balance_days', 'encashable_days', 'outstanding_balance'}
CHANGE_FIELDS = {
    'LEAVE_ENCASHMENT': {'encashed_days', 'balance_days', 'encashable_days'},
    'LOAN_RECOVERY': {'outstanding_balance', 'installments_paid', 'status'},
    'BONUS_AWARD': {'status'}, 'REIMBURSEMENT_CLAIM': {'status'},
}


def canonical(value):
    if isinstance(value, Decimal):
        if not value.is_finite(): raise ValueError('Non-finite decimal')
        return format(value.normalize(), 'f') if value else '0'
    if isinstance(value, (UUID, date, datetime)): return str(value)
    if value is None or type(value) in (str, int, bool): return value
    raise ValueError('Unsupported row image value')


def restoration(kind, current, before, after):
    if kind not in CHANGE_FIELDS or not isinstance(before, dict) or not isinstance(after, dict):
        raise ValueError('Unsupported reversal image')
    if current != after or before.keys() != after.keys():
        raise ValueError('Business row changed since posting')
    changed = {k for k in before if before[k] != after[k]}
    if not changed or not changed <= CHANGE_FIELDS[kind]:
        raise ValueError('Unexpected reversal fields')
    result = {}
    for k in changed:
        value = before[k]
        if k in DECIMAL_FIELDS:
            if value is not None:
                value = Decimal(value)
                if not value.is_finite() or value < 0: raise ValueError('Invalid balance')
        elif k == 'installments_paid':
            if type(value) is not int or value < 0: raise ValueError('Invalid installment count')
        elif k == 'status':
            if value != ('ACTIVE' if kind == 'LOAN_RECOVERY' else 'APPROVED'):
                raise ValueError('Invalid original state')
        result[k] = value
    return result
