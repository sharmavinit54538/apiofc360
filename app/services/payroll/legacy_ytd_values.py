"""Exact input validation for legacy YTD history imports."""
from decimal import Decimal, InvalidOperation

MAX_PAISE = 2**63 - 1


def parse_amount(value, field, *, minor):
    if isinstance(value, (bool, float)):
        raise ValueError(f'{field}: supply exact decimal text or integer, not float/bool.')
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            raise ValueError(f'{field}: nonnegative finite amount required.')
        if not minor:
            # Bound before scaling to avoid context overflow and precision loss.
            if number > Decimal(MAX_PAISE) / 100:
                raise ValueError(f'{field}: amount out of range.')
            # Decimal exponent and digits give exact minor unit validation.
            if number != number.quantize(Decimal('0.01')):
                raise ValueError(f'{field}: fractional paise not supported.')
            number = number * 100
        if number > MAX_PAISE or number != number.to_integral_value():
            raise ValueError(f'{field}: exact integer paise required.')
        return int(number)
    except (InvalidOperation, TypeError, OverflowError) as exc:
        raise ValueError(f'{field}: invalid amount.') from exc


def read_amount(row, base, *aliases, default=0):
    values = []
    for key in (base, *aliases):
        for name, minor in ((key, False), (key + '_paise', True)):
            if row.get(name) not in (None, ''):
                values.append(parse_amount(row[name], name, minor=minor))
    if not values:
        return default
    if any(v != values[0] for v in values):
        raise ValueError(f'{base}: conflicting supplied amount aliases.')
    return values[0]


def validate_totals(gross, deductions, net, statutory):
    total = sum(statutory)
    if deductions is None:
        deductions = total
    if not 0 <= total <= deductions <= gross <= MAX_PAISE:
        raise ValueError('YTD gross, deductions and statutory deductions do not reconcile.')
    if net is None:
        net = gross - deductions
    if net != gross - deductions:
        raise ValueError('YTD net must equal gross less total deductions.')
    return deductions, net
