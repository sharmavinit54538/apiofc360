"""Pure exact remaining-source posting values; no database side effects."""
from decimal import Decimal
from app.services.payroll.fnf_remaining_source_evidence import exact_decimal, leave_evidence, loan_evidence
from app.services.payroll.money import round_paise

def leave_delta(row, evidence, amount, wage_paise):
    """Recompute quantity and exact paise; usage and encashment remain distinct."""
    fresh = leave_evidence(row)
    basis, divisor = row.encashment_base, row.encashment_divisor
    if (row.encashable is not True or row.year is None or basis not in {'BASIC','GROSS'}
            or divisor not in {26,30} or evidence != dict(fresh, basis=basis, divisor=divisor)):
        raise ValueError('Leave entitlement or evidence changed.')
    days = exact_decimal(fresh['candidate_days'], 'days', allow_zero=False)
    if days != days.quantize(Decimal('0.01')) or type(wage_paise) is not int or wage_paise <= 0:
        raise ValueError('Invalid leave quantity or wage.')
    if round_paise(Decimal(wage_paise) * days / divisor) != amount:
        raise ValueError('Leave posting amount mismatch.')
    new_encashed = Decimal(fresh['encashed_days']) + days
    if new_encashed > Decimal('999999.99'):
        raise ValueError('Leave encashment exceeds ledger range.')
    return {'encashed_days': new_encashed,
        'balance_days': None if row.balance_days is None else Decimal(fresh['remaining_days']) - days,
        'encashable_days': None if row.encashable_days is None else Decimal(fresh['encashable_days']) - days}


def loan_delta(row, installments, evidence, amount, *, period=None, allow_partial=False):
    """Exact isolated-review debit. A partial balance stays on ownership hold.

    Existing DEDUCTED rows establish ledger arithmetic, not bank recovery.
    The period must follow every historical installment. This does not authorize
    a production partial-source reservation or subsequent residual collection.
    """
    fresh = loan_evidence(row, installments)
    if (fresh != evidence or fresh['issues'] or row.status != 'ACTIVE' or not row.approved_by
        or type(row.total_installments) is not int or not 0 <= row.installments_paid < row.total_installments
        or type(amount) is not int or not 0 < amount <= fresh['outstanding_paise']
        or fresh['emi_paise'] <= 0):
        raise ValueError('Loan history, approval or exact outstanding requires reconciliation.')
    if period is None:
        if installments:
            raise ValueError('Historical recovery requires an explicit period.')
    else:
        if (not isinstance(period, tuple) or len(period) != 2 or any(type(x) is not int for x in period)
                or not 1 <= period[0] <= 9999 or not 1 <= period[1] <= 12):
            raise ValueError('Invalid loan recovery period.')
        start = (row.start_from_year, row.start_from_month)
        if start > period or not 1 <= start[0] <= 9999 or not 1 <= start[1] <= 12:
            raise ValueError('Invalid loan start period.')
        for item in fresh['installments']:
            key = (item['period_year'], item['period_month'])
            if not start <= key < period or item['fnf_settlement_id'] is not None:
                raise ValueError('Historical installment is not an earlier regular deduction.')
    residual = fresh['outstanding_paise'] - amount
    if residual and (allow_partial is not True or period is None or row.installments_paid + 1 >= row.total_installments):
        raise ValueError('Partial recovery requires explicit review and remaining schedule capacity.')
    return {'outstanding_balance': Decimal(residual)/100, 'installments_paid': row.installments_paid+1,
            'status': 'ACTIVE' if residual else 'CLOSED'}
