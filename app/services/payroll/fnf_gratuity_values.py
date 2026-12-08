"""Provisional gratuity arithmetic; no entitlement or tax authorization.

Post-21-Nov-2025 FTE eligibility estimate uses a one-year anniversary. A
joining date is not verified contract commencement or continuous-service proof.
Calendar anniversary fractions are an explicit estimate convention for FTE.
Source: Ministry of Labour and Employment, Additional FAQs 16-Mar-2026,
questions 6, 10, 13, 14, 17 and 19. The actual statutory wage definition,
service history, exit reason, policy enhancements, cap and tax require review.
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from typing import Optional
from app.services.payroll.fnf_remaining_source_evidence import exact_paise

CODE_START = date(2025, 11, 21)
DIRECT_FIXED_TERM = frozenset({'FIXED_TERM', 'FIXED_TERM_CONTRACT'})
SEASONAL_MULTIPLIER_DAYS = 7
DEFAULT_STATUTORY_DAYS_DENOM = 26
INTEREST_RATE_SEC_7_3A = Decimal('10')


def add_months(value, months):
    year, month = divmod(value.year * 12 + value.month - 1 + months, 12)
    if year > 9999:
        return None
    month += 1
    return date(year, month, min(value.day, monthrange(year, month)[1]))


def service_years(
    start,
    end,
    *,
    worked_days_in_final_year: Optional[int] = None,
    is_five_day_week: bool = False,
    is_mine_below_ground: bool = False,
):
    """Calculate completed service years & 6-month / 240-day / 190-day rounding."""
    if type(start) is not date or type(end) is not date or end < start:
        raise ValueError('Valid joining and last-working dates are required.')
    years = end.year - start.year
    if add_months(start, years * 12) > end:
        years -= 1
    anniversary = add_months(start, years * 12)
    six_months = add_months(anniversary, 6)
    day_threshold = 190 if (is_five_day_week or is_mine_below_ground) else 240
    # Sec 2A Payment of Gratuity Act / Sec 53 Social Security Code deemed continuous service:
    # completing 4 years + 240/190 days qualifies as 5 years; >6 months or >=threshold rounds up.
    if worked_days_in_final_year is not None:
        if years == 4 and int(worked_days_in_final_year) >= day_threshold:
            return 5, False
        rounded = (years >= 5 and int(worked_days_in_final_year) >= day_threshold) or bool(six_months and end > six_months)
        return years, rounded
    return years, bool(six_months and end > six_months)


def calculate_gratuity_interest_and_deadline(
    gratuity_paise: int,
    payable_from_date: Optional[date],
    *,
    actual_payment_date: Optional[date] = None,
    employee_fault_delay: bool = False,
    interest_rate_pct: Decimal = INTEREST_RATE_SEC_7_3A,
) -> dict:
    """Compute Sec 7(3)/(3A) 30-day statutory payment deadline and 10% simple interest."""
    if payable_from_date is None or gratuity_paise <= 0:
        return {
            'payment_due_date': (payable_from_date + timedelta(days=30)).isoformat() if payable_from_date else None,
            'overdue_days': 0,
            'interest_due_paise': 0,
            'interest_rate_pct': float(interest_rate_pct),
        }
    due = payable_from_date + timedelta(days=30)
    as_of = actual_payment_date
    if as_of is None or as_of <= due or employee_fault_delay:
        return {
            'payment_due_date': due.isoformat(),
            'overdue_days': 0,
            'interest_due_paise': 0,
            'interest_rate_pct': float(interest_rate_pct),
        }
    overdue = (as_of - due).days
    interest_dec = Decimal(gratuity_paise) * (as_decimal_pct := (interest_rate_pct / Decimal('100'))) * Decimal(overdue) / Decimal('365')
    interest_paise = min(gratuity_paise, int(interest_dec.quantize(Decimal('1'), rounding=ROUND_HALF_UP)))
    return {
        'payment_due_date': due.isoformat(),
        'overdue_days': overdue,
        'interest_due_paise': interest_paise,
        'interest_rate_pct': float(interest_rate_pct),
    }


def calculate_gratuity_tax_breakdown(
    paid_gratuity_paise: int,
    *,
    last_drawn_monthly_wage_paise: int,
    completed_years_service: Decimal | int,
    is_government_employee: bool = False,
    covered_by_gratuity_act: bool = True,
    prior_exempt_gratuity_paise: int = 0,
) -> dict:
    """Split paid gratuity into Sec 10(10) / ITA 2025 exempt vs taxable components."""
    paid = max(0, int(paid_gratuity_paise or 0))
    if paid <= 0:
        return {'exempt_gratuity_paise': 0, 'taxable_gratuity_paise': 0}
    if is_government_employee:
        return {'exempt_gratuity_paise': paid, 'taxable_gratuity_paise': 0}
    statutory_tax_cap = max(0, exact_paise(STATUTORY_CAP_2026, 'tax ceiling') - max(0, int(prior_exempt_gratuity_paise or 0)))
    years_dec = Decimal(str(completed_years_service))
    if covered_by_gratuity_act:
        formula_cap = int(
            (Decimal(max(0, last_drawn_monthly_wage_paise)) * Decimal(15) * years_dec / Decimal(26)).quantize(
                Decimal('1'), rounding=ROUND_HALF_UP
            )
        )
    else:
        completed_floor = int(years_dec)
        formula_cap = (max(0, last_drawn_monthly_wage_paise) * completed_floor) // 2
    exempt = min(paid, formula_cap, statutory_tax_cap)
    return {'exempt_gratuity_paise': exempt, 'taxable_gratuity_paise': max(0, paid - exempt)}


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


def gratuity_review(
    basic,
    da,
    start,
    end,
    *,
    employment_type=None,
    exit_type=None,
    policy_cap=None,
    statutory_wage=None,
    fixed_term_pro_rata=True,
    worked_days_in_final_year: Optional[int] = None,
    attendance_evidence_status: Optional[str] = None,
    is_five_day_week: bool = False,
    is_mine_below_ground: bool = False,
    is_seasonal: bool = False,
    seasons_worked: Optional[int] = None,
    dismissal_forfeiture_ground: Optional[str] = None,
    damage_caused_paise: int = 0,
    is_government_employee: bool = False,
    covered_by_gratuity_act: bool = True,
    prior_exempt_gratuity_paise: int = 0,
    actual_payment_date: Optional[date] = None,
    employee_fault_delay: bool = False,
):
    """Itemized eligibility estimate, explicit reasons, never payout authority.

    Includes Sec 2A(2) 240/190 worked-day continuity, seasonal 7-day calculation,
    Sec 4(6) forfeiture, Sec 7(3A) 30-day deadline & 10% simple interest, and
    Sec 10(10) exempt vs taxable gratuity breakdown.
    """
    reasons = []
    result = {'eligible_estimate': None, 'amount_paise': 0,
              'uncapped_amount_paise': None, 'cap_applied': False,
              'statutory_cap_paise': exact_paise(STATUTORY_CAP_2026,'statutory cap'),
              'configured_policy_cap_paise': None, 'ex_gratia_review_required': False,
              'wage_basis_paise': None, 'basic_paise': None, 'da_paise': None,
              'exit_event': str(exit_type or '').strip().upper(),
              'service_years': None,
              'worked_days_in_final_year': worked_days_in_final_year,
              'attendance_evidence_status': attendance_evidence_status,
              'reason_codes': reasons,
              'exempt_gratuity_paise': 0, 'taxable_gratuity_paise': 0,
              'forfeited_paise': 0, 'payment_due_date': None,
              'interest_due_paise': 0, 'overdue_days': 0,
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
        years, rounded=service_years(
            start,
            end,
            worked_days_in_final_year=worked_days_in_final_year,
            is_five_day_week=is_five_day_week,
            is_mine_below_ground=is_mine_below_ground,
        )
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
    raw_years, _ = service_years(
        start,
        end,
        worked_days_in_final_year=None,
        is_five_day_week=is_five_day_week,
        is_mine_below_ground=is_mine_below_ground,
    )
    day_threshold = 190 if (is_five_day_week or is_mine_below_ground) else 240
    if not exception and not pro_rata and raw_years == 4:
        anniv_4 = add_months(start, 48)
        cal_days_in_5th = ((end - anniv_4).days + 1) if anniv_4 and end >= anniv_4 else 0
        if cal_days_in_5th >= day_threshold and str(attendance_evidence_status or '').upper() in {'MISSING', 'PARTIAL'} and worked_days_in_final_year is None:
            result['eligible_estimate'] = None
            reasons.extend(['GRATUITY_ATTENDANCE_EVIDENCE_REQUIRED', 'GRATUITY_4Y_240D_JUDICIAL_REVIEW_REQUIRED'])
            return result
        if worked_days_in_final_year is not None and int(worked_days_in_final_year) >= day_threshold:
            reasons.append('GRATUITY_4Y_240D_JUDICIAL_REVIEW_REQUIRED')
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
        if is_seasonal and seasons_worked is not None:
            uncapped = Decimal(wage) * Decimal(SEASONAL_MULTIPLIER_DAYS) * Decimal(max(0, int(seasons_worked))) / Decimal(DEFAULT_STATUTORY_DAYS_DENOM)
        else:
            uncapped = Decimal(wage) * Decimal(15) * service / Decimal(DEFAULT_STATUTORY_DAYS_DENOM)
        result['uncapped_amount_paise'] = int(uncapped.quantize(Decimal('1'),rounding=ROUND_HALF_UP))
        result['cap_applied'] = uncapped > Decimal(result['statutory_cap_paise'])
        if result['cap_applied']:
            reasons.append('CAP_APPLIED')
        payable = min(result['uncapped_amount_paise'], result['statutory_cap_paise'])
        forf = str(dismissal_forfeiture_ground or '').strip().upper()
        if forf in {'RIOTOUS_VIOLENT_CONDUCT', 'MORAL_TURPITUDE', 'FULL_FORFEITURE'}:
            result['forfeited_paise'] = payable
            payable = 0
            reasons.append('GRATUITY_FULL_FORFEITURE_REVIEW_REQUIRED')
        elif forf in {'WILLFUL_OMISSION_DAMAGE', 'PARTIAL_FORFEITURE'}:
            dmg = max(0, int(damage_caused_paise or 0))
            forfeited = min(payable, dmg)
            result['forfeited_paise'] = forfeited
            payable -= forfeited
            reasons.append('GRATUITY_PARTIAL_FORFEITURE_DAMAGE_REVIEW_REQUIRED')
        result['amount_paise'] = payable
        tax_info = calculate_gratuity_tax_breakdown(
            payable,
            last_drawn_monthly_wage_paise=wage,
            completed_years_service=service,
            is_government_employee=is_government_employee,
            covered_by_gratuity_act=covered_by_gratuity_act,
            prior_exempt_gratuity_paise=prior_exempt_gratuity_paise,
        )
        result.update(tax_info)
        deadline_info = calculate_gratuity_interest_and_deadline(
            payable,
            end,
            actual_payment_date=actual_payment_date,
            employee_fault_delay=employee_fault_delay,
        )
        result.update(deadline_info)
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
