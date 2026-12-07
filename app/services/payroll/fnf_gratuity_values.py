"""Provisional gratuity arithmetic; no entitlement or tax authorization.

Post-21-Nov-2025 FTE eligibility estimate uses a one-year anniversary. A
joining date is not verified contract commencement or continuous-service proof.
Calendar anniversary fractions are an explicit estimate convention for FTE.
Source: Ministry of Labour and Employment, Additional FAQs 16-Mar-2026,
questions 6, 10, 13, 14, 17 and 19. The actual statutory wage definition,
service history, exit reason, policy enhancements, cap and tax require review.
"""
from calendar import monthrange
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
from app.services.payroll.fnf_remaining_source_evidence import exact_paise

CODE_START = date(2025, 11, 21)
DIRECT_FIXED_TERM = frozenset({'FIXED_TERM', 'FIXED_TERM_CONTRACT'})


def add_months(value, months):
    year, month = divmod(value.year * 12 + value.month - 1 + months, 12)
    if year > 9999:
        return None
    month += 1
    return date(year, month, min(value.day, monthrange(year, month)[1]))


def service_years(start, end):
    if type(start) is not date or type(end) is not date or end < start:
        raise ValueError('Valid joining and last-working dates are required.')
    years = end.year - start.year
    if add_months(start, years * 12) > end:
        years -= 1
    anniversary = add_months(start, years * 12)
    six_months = add_months(anniversary, 6)
    return years, bool(six_months and end > six_months)


def gratuity_estimate(basic, da, start, end, *, min_years=5, employment_type=None,
                      fixed_term_pro_rata=True, ceiling=Decimal('2000000.00')):
    if type(min_years) is not int or min_years < 0 or type(fixed_term_pro_rata) is not bool:
        raise ValueError('Invalid gratuity policy inputs.')
    wage = exact_paise(basic, 'basic') + exact_paise(0 if da is None else da, 'DA')
    cap = None if ceiling is None else exact_paise(ceiling, 'gratuity ceiling')
    if start is None or end is None:
        return Decimal('0.00')
    years, rounded = service_years(start, end)
    if end == start or not wage:
        return Decimal('0.00')
    direct_fte = str(employment_type or '').strip().upper() in DIRECT_FIXED_TERM
    with localcontext() as ctx:
        ctx.prec = 40
        if direct_fte and fixed_term_pro_rata:
            if end >= CODE_START and years < 1:
                return Decimal('0.00')  # ordinary FTE estimate, exceptions reviewed separately
            anniversary = add_months(start, 12 * years)
            next_anniversary = add_months(start, 12 * (years + 1))
            residual = (end - anniversary).days
            if next_anniversary is None and residual:
                raise ValueError('Service date exceeds supported calendar range.')
            fraction = Decimal(residual) / (next_anniversary - anniversary).days if residual else Decimal(0)
            service = Decimal(years) + fraction
        else:
            if years < min_years:
                return Decimal('0.00')
            service = Decimal(years + int(rounded))
        paise = Decimal(wage) * 15 * service / 26
        if cap is not None:
            paise = min(paise, Decimal(cap))
        return paise.quantize(Decimal('1'), rounding=ROUND_HALF_UP) / Decimal(100)

# Ministry of Labour & Employment FAQ compilation as of 25 October 2026,
# Q71, Q73, Q75, Q128–129. Effective-dated statutory wage and entitlement
# review is still required, including deemed continuous-service rules.
STATUTORY_CAP_2026 = Decimal('2000000.00')


def gratuity_review(basic, da, start, end, *, employment_type=None, exit_type=None,
                    policy_cap=None, statutory_wage=None, fixed_term_pro_rata=True):
    """Itemized eligibility estimate, explicit reasons, never payout authority.

    ``statutory_wage`` is an independently verified wage figure when available.
    Joining date is not continuous-service or contract evidence. A higher
    company limit is flagged as a separate enhanced-benefit policy; it does
    not silently raise the statutory ceiling or authorize ex-gratia.
    """
    reasons = []
    result = {'eligible_estimate': None, 'amount_paise': 0,
              'uncapped_amount_paise': None, 'cap_applied': False,
              'statutory_cap_paise': exact_paise(STATUTORY_CAP_2026,'statutory cap'),
              'configured_policy_cap_paise': None, 'ex_gratia_review_required': False,
              'wage_basis_paise': None, 'basic_paise': None, 'da_paise': None,
              'exit_event': str(exit_type or '').strip().upper(),
              'service_years': None, 'reason_codes': reasons,
              'payout_authorized': False}
    if policy_cap is None:
        reasons.append('GRATUITY_CAP_CONFIGURATION_REVIEW_REQUIRED')
    else:
        try:
            cap=exact_paise(policy_cap,'configured cap')
            result['configured_policy_cap_paise']=cap
            if cap > result['statutory_cap_paise']:
                result['ex_gratia_review_required']=True
                reasons.append('GRATUITY_ENHANCED_BENEFIT_REVIEW_REQUIRED')
            elif cap != result['statutory_cap_paise']:
                reasons.append('GRATUITY_CONFIGURED_CAP_BELOW_STATUTORY_LIMIT')
        except ValueError:
            reasons.append('GRATUITY_INVALID_CAP_CONFIGURATION')
    try:
        years, rounded=service_years(start,end)
        result['service_years']=years
    except (ValueError,TypeError):
        reasons.append('GRATUITY_SERVICE_HISTORY_REQUIRED');return result
    try:
        result['basic_paise']=exact_paise(basic,'basic')
        result['da_paise']=exact_paise(da,'DA')
        wage=result['basic_paise']+result['da_paise']
        if wage <= 0:
            raise ValueError('missing wage')
        if statutory_wage is not None:
            verified=exact_paise(statutory_wage,'statutory wage')
            if verified < wage:
                raise ValueError('wage below basic + DA')
            wage=verified
        elif end >= CODE_START:
            reasons.append('GRATUITY_LAST_DRAWN_STATUTORY_WAGES_REQUIRE_REVIEW')
        result['wage_basis_paise']=wage
    except ValueError:
        reasons.extend(['GRATUITY_WAGE_EVIDENCE_REQUIRED', 'MISSING_BASIC_DA']);return result
    event=str(exit_type or '').strip().upper()
    direct=str(employment_type or '').strip().upper() in DIRECT_FIXED_TERM
    exception=event in {'DEATH','DISABLEMENT','DISABILITY'}
    pro_rata=(event=='DEATH' and end>=CODE_START) or (direct and fixed_term_pro_rata and event in {'CONTRACT_END','CONTRACT_EXPIRY','FIXED_TERM_EXPIRY'})
    if exception:
        reasons.append('GRATUITY_EXCEPTION_EVENT_REQUIRES_EVIDENCE')
    elif direct:
        reasons.append('GRATUITY_CONTRACT_CONTINUITY_REQUIRES_EVIDENCE')
        if event not in {'CONTRACT_END','CONTRACT_EXPIRY','FIXED_TERM_EXPIRY'}:
            reasons.append('GRATUITY_FIXED_TERM_EXIT_EVENT_REQUIRES_REVIEW')
    if end==start:
        reasons.append('GRATUITY_SERVICE_HISTORY_REQUIRED');return result
    if not exception and years < (1 if pro_rata and end>=CODE_START else 5):
        result['eligible_estimate']=False
        reasons.extend(['GRATUITY_MINIMUM_SERVICE_NOT_MET', 'INELIGIBLE_TENURE'])
        return result
    result['eligible_estimate']=True
    reasons.append('GRATUITY_CONTINUOUS_SERVICE_REQUIRES_EVIDENCE')
    if event=='DEATH':
        reasons.append('GRATUITY_BENEFICIARY_REVIEW_REQUIRED')
    if event in {'DISABLEMENT','DISABILITY'}:
        reasons.append('GRATUITY_DISABLEMENT_WAGE_HISTORY_REQUIRES_REVIEW')
    with localcontext() as ctx:
        ctx.prec=40
        service=Decimal(years+int(rounded))
        if pro_rata:
            anniversary=add_months(start,years*12)
            next_anniversary=add_months(start,(years+1)*12)
            if next_anniversary is None:
                reasons.append('GRATUITY_SERVICE_HISTORY_REQUIRED');return result
            service=Decimal(years)+Decimal((end-anniversary).days)/Decimal((next_anniversary-anniversary).days)
        uncapped = Decimal(wage)*15*service/26
        result['uncapped_amount_paise'] = int(uncapped.quantize(Decimal('1'),rounding=ROUND_HALF_UP))
        result['cap_applied'] = uncapped > Decimal(result['statutory_cap_paise'])
        if result['cap_applied']:
            reasons.append('CAP_APPLIED')
        result['amount_paise'] = min(result['uncapped_amount_paise'], result['statutory_cap_paise'])
    return result


def gratuity_posting_blockers(breakup):
    """Reject unverified positive gratuity even if the general blocker list is empty.

    This is a gate, not an entitlement approval workflow. Do not accept
    client-supplied ``payout_authorized`` as evidence. Current server preview
    intentionally cannot set it true; canonical recomputation remains required.
    """
    amount = breakup.get('gratuity_paise')
    if type(amount) is not int or amount < 0:
        return {'GRATUITY_INVALID_POSTING_AMOUNT'}
    review = breakup.get('gratuity_validation')
    if not amount:
        if isinstance(review, dict) and review.get('eligible_estimate') is None:
            return {'GRATUITY_ENTITLEMENT_REVIEW_REQUIRED'}
        return set()
    # The pure snapshot gate cannot trust a JSON claim. The posting service
    # independently looks up the persisted, current finance authorization.
    return {'GRATUITY_VERIFIED_ENTITLEMENT_REQUIRED'}
