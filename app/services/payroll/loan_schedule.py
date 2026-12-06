"""Exact EMI schedule safeguards shared by both regular payroll writers.
Not proof of loan disbursement or bank recovery. Unexplained balloons fail closed.
"""
from decimal import Decimal, InvalidOperation


def exact_positive_money(value, field):
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field}: positive money required")
    try:
        number = Decimal(str(value))
        if not number.is_finite() or not 0 < number <= Decimal("999999999999.99"):
            raise ValueError(f"{field}: invalid monetary range")
        if number != number.quantize(Decimal("0.01")):
            raise ValueError(f"{field}: maximum two decimal places")
    except (InvalidOperation, TypeError) as exc:
        raise ValueError(f"{field}: invalid money") from exc
    return number


def installment_amount(outstanding, emi, paid, total, *, scheduled=None):
    """Return the exact deduction, correcting only bounded final rounding drift."""
    if type(paid) is not int or type(total) is not int or not 0 <= paid < total:
        raise ValueError("Loan installment count requires reconciliation")
    balance = exact_positive_money(outstanding, "outstanding")
    regular = exact_positive_money(emi, "EMI")
    proposed = regular if scheduled is None else exact_positive_money(scheduled, "scheduled EMI")
    if paid + 1 == total:
        # At most one paise per scheduled installment of cumulative rounding.
        if balance > proposed + Decimal(total) / 100:
            raise ValueError("Final EMI exceeds schedule rounding tolerance; reconcile loan")
        return balance
    return min(balance, proposed)
