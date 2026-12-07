"""Non-authoritative statutory history comparison in exact minor units."""
from datetime import date

COMPONENTS = ('PF','ESI','PT','TDS','GRATUITY','BONUS','LEAVE_ENCASHMENT')


def exact_nonnegative(value):
    if type(value) is not int or not 0 <= value <= 2**63-1:
        raise ValueError('Exact nonnegative paise required.')
    return value


def history_review(*, joining_date, as_of, current, history, assessed=None):
    if type(as_of) is not date or (joining_date is not None and (type(joining_date) is not date or joining_date>as_of)):
        raise ValueError('Invalid statutory review dates.')
    fy=date(as_of.year-(as_of.month<4),4,1)
    start=max(fy,joining_date or fy)
    start_month=start.year*12+start.month-1
    end_month=as_of.year*12+as_of.month-1
    expected={f'{i//12:04d}-{i%12+1:02d}' for i in range(start_month,end_month)}
    rows={}; issues=[]
    for row in history:
        month=row['month']
        if month not in expected:
            continue
        if month in rows:
            issues.append('DUPLICATE_HISTORY_MONTH:'+month)
            continue
        rows[month]=row
    gaps=sorted(expected-set(rows))
    if gaps: issues.append('PARTIAL_STATUTORY_HISTORY')
    if joining_date is None: issues.append('JOINING_DATE_EVIDENCE_MISSING')
    lines=[]
    for component in COMPONENTS:
        estimate=exact_nonnegative(current[component])
        available=[exact_nonnegative(row['amounts'][component]) for row in rows.values() if row['amounts'].get(component) is not None]
        observed=sum(available)
        if observed > 2**63-1: raise ValueError('Statutory history total exceeds ledger range.')
        complete=not gaps and not issues and len(available)==len(expected)
        target=None if assessed is None or assessed.get(component) is None else exact_nonnegative(assessed[component])
        delta=None if not complete or target is None else target-(observed+estimate)
        lines.append(dict(component=component,observed_history_paise=observed if available else None,
            history_complete=complete,fnf_estimate_paise=estimate,assessed_total_paise=target,delta_paise=delta,
            status='UNVERIFIED_HISTORY' if not complete else 'ASSESSMENT_REQUIRED' if delta is None else 'MATCH' if delta==0 else 'SHORTFALL' if delta>0 else 'EXCESS'))
    return dict(financial_year=f'{fy.year}-{fy.year+1}',as_of=as_of.isoformat(),missing_months=gaps,issues=sorted(set(issues)),
                source_ids=sorted(str(r['source_id']) for r in rows.values()),lines=lines,payout_authorized=False)
