"""Phase 2C review helpers. Exact, read-only source evidence, never payment authority.

No balance mutation, reservation, legal entitlement or tax determination here.
"""
from decimal import Decimal, InvalidOperation


BONUS_TYPES = frozenset({'bonus', 'one_time_bonus', 'statutory_bonus'})
REIMBURSEMENT_TYPES = frozenset({'reimbursement'})
LOAN_TYPES = frozenset({'loan_recovery', 'advance_recovery'})


def exact_decimal(value, field, *, allow_zero=True):
    if value is None or isinstance(value, (bool, float)):
        raise ValueError(f'{field}: exact decimal required.')
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f'{field}: invalid decimal.') from exc
    if not result.is_finite() or result < 0 or (not allow_zero and not result):
        raise ValueError(f'{field}: invalid nonnegative amount.')
    return result


def exact_paise(value, field):
    amount = exact_decimal(value, field)
    scaled = amount * 100
    if scaled != scaled.to_integral_value() or scaled > 2**63 - 1:
        raise ValueError(f'{field}: amount must be exact integer paise within range.')
    return int(scaled)


def leave_evidence(balance):
    allocated = exact_decimal(balance.allocated_days, 'allocated_days')
    carried = exact_decimal(balance.carried_forward_days, 'carried_forward_days')
    used = exact_decimal(balance.used_days, 'used_days')
    encashed = exact_decimal(getattr(balance, 'encashed_days', 0) or 0, 'encashed_days')
    remaining = (exact_decimal(balance.balance_days, 'balance_days')
                 if balance.balance_days is not None else allocated + carried - used - encashed)
    if remaining < 0:
        raise ValueError('Negative leave ledger balance requires reconciliation.')
    cap = (exact_decimal(balance.encashable_days, 'encashable_days')
           if balance.encashable_days is not None else None)
    eligible = remaining if cap is None else min(remaining, cap)
    return {'allocated_days': str(allocated), 'carried_forward_days': str(carried),
            'used_days': str(used), 'encashed_days': str(encashed), 'remaining_days': str(remaining),
            'balance_days': None if balance.balance_days is None else str(balance.balance_days),
            'encashable_days': None if cap is None else str(cap),
            'candidate_days': str(eligible), 'explicit_encashable': balance.encashable,
            'year': balance.year, 'leave_type': str(balance.leave_type),
            'encashment_base': str(balance.encashment_base),
            'encashment_divisor': balance.encashment_divisor}


def loan_evidence(loan, installments, *, history_available=True):
    principal = exact_paise(loan.principal_amount, 'loan principal')
    outstanding = exact_paise(loan.outstanding_balance, 'loan outstanding')
    emi = exact_paise(loan.emi_amount, 'loan EMI')
    issues = set()
    if outstanding > principal:
        issues.add('LOAN_BALANCE_EXCEEDS_PRINCIPAL')
    if str(loan.loan_type).upper() not in {'LOAN', 'ADVANCE'}:
        issues.add('UNKNOWN_LOAN_TYPE')
    if (type(loan.installments_paid) is not int or type(loan.total_installments) is not int
            or not 0 <= loan.installments_paid <= loan.total_installments):
        issues.add('INVALID_LOAN_INSTALLMENT_COUNT')
    if not history_available:
        issues.add('LOAN_INSTALLMENT_HISTORY_UNAVAILABLE')
    rows, deducted, count = [], 0, 0
    # Chronological ledger and version details are evidence, not bank receipts.
    seen = set()
    for row in sorted(installments, key=lambda r: (r.period_year, r.period_month, str(r.id))):
        key = (row.period_year, row.period_month)
        if key in seen or not 1 <= row.period_month <= 12 or not 1 <= row.period_year <= 9999:
            issues.add('INVALID_LOAN_INSTALLMENT_PERIOD')
        seen.add(key)
        amount = exact_paise(row.emi_amount, 'installment amount')
        after = exact_paise(row.balance_after, 'installment balance_after')
        status = str(row.status).upper()
        if amount <= 0:
            issues.add('INVALID_LOAN_INSTALLMENT_AMOUNT')
        if status == 'DEDUCTED':
            deducted += amount
            count += 1
            if principal - deducted != after:
                issues.add('LOAN_INSTALLMENT_BALANCE_MISMATCH')
        else:
            issues.add('LOAN_INSTALLMENT_STATUS_REQUIRES_REVIEW')
        rows.append({'id': str(row.id), 'period_year': row.period_year,
                     'period_month': row.period_month, 'status': status,
                     'amount_paise': amount, 'balance_after_paise': after,
                     'pay_cycle_id': str(row.pay_cycle_id) if row.pay_cycle_id else None,
                     'fnf_settlement_id': str(row.fnf_settlement_id) if getattr(row, 'fnf_settlement_id', None) else None})
    if principal - deducted != outstanding or count != loan.installments_paid:
        issues.add('LOAN_HISTORY_DOES_NOT_RECONCILE')
    return {'principal_paise': principal, 'outstanding_paise': outstanding,
            'emi_paise': emi, 'deducted_paise': deducted, 'installments_paid': loan.installments_paid,
            'total_installments': loan.total_installments, 'loan_type': str(loan.loan_type),
            'approved_by': str(loan.approved_by) if loan.approved_by else None,
            'installments': rows, 'issues': sorted(issues), 'payment_verified': False}


def award_hold(row, *, aliases_present, reimbursement=False):
    """An approved status alone is not evidence that a claim is unposted."""
    status = str(row.status or '').upper()
    if reimbursement and any(getattr(row, f, None) is not None for f in
                             ('paid_at', 'paid_by', 'payment_reference', 'payment_method')):
        return 'CLAIM_PAYMENT_EVIDENCE_REQUIRES_REVIEW'
    if status != 'APPROVED' or row.pay_cycle_id is not None:
        return 'PAY_CYCLE_OWNERSHIP_REQUIRES_REVIEW'
    if not row.approved_by or not row.approved_at:
        return 'APPROVAL_EVIDENCE_MISSING'
    if aliases_present:
        return 'DERIVED_SOURCE_PROVENANCE_REQUIRED'
    return None
