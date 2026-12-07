"""Exact bank feed evidence validation; never infer an amount from payroll."""
from decimal import Decimal, InvalidOperation


def bank_feed_amount_paise(row):
    """Require evidence, reject fractional paise, booleans and conflicting fields."""
    def parse(value, scale):
        if isinstance(value, (bool, float)) or value is None:
            raise ValueError('Bank amount must be exact decimal evidence.')
        try:
            amount = Decimal(str(value)) * scale
            if (not amount.is_finite() or amount < 0 or amount > 2**63 - 1
                    or amount != amount.to_integral_value()):
                raise ValueError('Bank amount must be nonnegative integer paise.')
            return int(amount)
        except (InvalidOperation, OverflowError) as exc:
            raise ValueError('Invalid bank amount.') from exc
    values = [parse(row[key], scale) for key, scale in
              (('amount_paise', 1), ('amountPaise', 1), ('amount', 100))
              if row.get(key) is not None]
    if not values:
        raise ValueError('Bank amount is required for reconciliation.')
    if len(set(values)) != 1:
        raise ValueError('Conflicting bank amounts.')
    return values[0]


def missing_feed_items(items, seen):
    """Only payable, nonterminal items need a new bank result."""
    return {item.id for item in items if item.id not in seen
            and str(item.status).upper() not in {'PAID', 'SUCCESS', 'FAILED', 'HELD'}}
