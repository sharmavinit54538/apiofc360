"""Exact leave comparison. No inference across different entitlement semantics."""
from decimal import Decimal, InvalidOperation


def days(value):
    if isinstance(value, (bool, float)) or value is None:
        raise ValueError('Exact leave day quantity required')
    try:
        d = Decimal(value)
        if not d.is_finite() or d < 0 or d > Decimal('999999.99') or d != d.quantize(Decimal('.01')):
            raise ValueError('Invalid leave day quantity')
        return d.quantize(Decimal('.01'))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError('Invalid leave day quantity') from exc


def compare(policy_rows, balance_rows):
    """A=active policy ledger, B=persistent annual ledger; compare, never merge."""
    result = {'ledger_a_balance': None, 'ledger_b_balance': None, 'delta': None,
              'status': 'MISSING_LEDGER', 'can_correct': False}
    if len(policy_rows) > 1 or len(balance_rows) > 1:
        result['status'] = 'AMBIGUOUS_LEDGER'
        return result
    try:
        if policy_rows:
            p = policy_rows[0]
            total, used = days(p['total_days']), days(p['used_days'])
            a = max(Decimal(0), total - used)
            result['ledger_a_balance'] = format(a, '.2f')
        if balance_rows:
            b_row = balance_rows[0]
            allocated, consumed, carried, encashed = (days(b_row[k]) for k in ('allocated_days','used_days','carried_forward_days','encashed_days'))
            calculated = max(Decimal(0), allocated + carried - consumed - encashed)
            b = calculated if b_row['balance_days'] is None else days(b_row['balance_days'])
            result['ledger_b_balance'] = format(b, '.2f')
        if not policy_rows or not balance_rows:
            return result
        delta = a - b
        result['delta'] = format(delta, '.2f')
        result['status'] = 'MATCH' if delta == 0 else 'MISMATCH'
        # Only a stale explicit balance is eligible for correction. Neither
        # independent accrual history nor encashment/carry-forward is inferred.
        result['can_correct'] = bool(delta != 0 and total >= used and allocated == total
            and consumed == used and carried == encashed == 0 and b_row['balance_days'] is not None
            and b_row['year'] is not None)
        return result
    except (KeyError, ValueError):
        result.update(status='INVALID_LEDGER', can_correct=False, delta=None)
        return result
