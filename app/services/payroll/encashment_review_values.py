"""Exact leave encashment quote; no financial posting or duplicate claim."""
from datetime import date
from decimal import Decimal, localcontext
from uuid import UUID, uuid5
from app.services.payroll.fnf_remaining_source_evidence import exact_decimal, exact_paise
from app.services.payroll.money import round_paise


def quote(days, monthly, divisor):
    quantity = exact_decimal(days, 'leave days')
    if quantity > Decimal('999999.99') or quantity != quantity.quantize(Decimal('0.01')):
        raise ValueError('Invalid leave quantity precision or range.')
    if type(divisor) is not int or divisor not in {26,30}:
        raise ValueError('Invalid leave divisor.')
    wage = exact_paise(monthly, 'monthly wage')
    if quantity and not wage:
        raise ValueError('Positive encashment requires verified wage.')
    with localcontext() as ctx:
        ctx.prec = 40
        amount = round_paise(Decimal(wage)*quantity/divisor)
    if amount > 2**63-1:
        raise ValueError('Encashment amount exceeds ledger range.')
    return amount


def scheduled_quote(*, company_id, balance_id, cycle, trigger_date, as_of,
                    remaining, cap, threshold, eligible, monthly, divisor,
                    existing_keys=()):
    """Review explicit policy inputs. Keys are candidates, NOT durable claims."""
    if not all(isinstance(i,UUID) and i.int for i in (company_id,balance_id,cycle)):
        raise ValueError('Explicit scoped UUIDs required.')
    if type(trigger_date) is not date or type(as_of) is not date or type(eligible) is not bool:
        raise ValueError('Explicit trigger and eligibility required.')
    key = str(uuid5(company_id, f'encashment:{balance_id}:{cycle}'))
    result = dict(posting_key=key, eligible_days='0.00', amount_paise=0, posting_authorized=False)
    if key in existing_keys:
        return dict(result,status='ALREADY_POSTED_EVIDENCE')
    if as_of != trigger_date or not eligible:
        return dict(result,status='NOT_DUE_OR_INELIGIBLE')
    rem, max_days, floor = (exact_decimal(x,'leave policy days') for x in (remaining,cap,threshold))
    for n in (rem,max_days,floor):
        if n > Decimal('999999.99') or n != n.quantize(Decimal('.01')):
            raise ValueError('Invalid leave policy quantity.')
    days = min(max(rem-floor,Decimal(0)),max_days)
    if not days:
        return dict(result,status='ZERO_ELIGIBLE_DAYS')
    return dict(result,status='REVIEW_REQUIRED',eligible_days=format(days,'.2f'),amount_paise=quote(days,monthly,divisor))
