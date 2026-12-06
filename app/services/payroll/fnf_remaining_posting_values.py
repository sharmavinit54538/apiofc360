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


def loan_delta(row, installments, evidence, amount):
    """Review supports only a first and full recovery; prior deductions need proof."""
    fresh = loan_evidence(row, installments)
    if (fresh != evidence or fresh['issues'] or installments or row.installments_paid != 0
        or row.status != 'ACTIVE' or not row.approved_by or row.total_installments < 1
        or amount <= 0 or amount != fresh['outstanding_paise']):
        raise ValueError('Loan history, approval or exact outstanding requires reconciliation.')
    return {'outstanding_balance': Decimal('0.00'), 'installments_paid': 1, 'status': 'CLOSED'}


