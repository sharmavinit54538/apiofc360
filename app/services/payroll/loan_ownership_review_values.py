"""Exact reconciliation of explicitly supplied loan ownership evidence.

No inference from an employee's current cost centre, no payment authorization.
The caller must obtain approved subsidy, transfer and write-off records before
using this calculation in a financial posting.
"""
from datetime import date
from decimal import Decimal, localcontext, ROUND_DOWN
from app.services.payroll.fnf_remaining_source_evidence import exact_paise, exact_decimal


def reconcile(*, principal, recovered, subsidy, written_off, recorded_outstanding,
              ownership_history, as_of):
    if type(as_of) is not date:
        raise ValueError('Explicit reconciliation date required.')
    p, r, s, w, outstanding = (exact_paise(v,'principal evidence') for v in
                              (principal,recovered,subsidy,written_off,recorded_outstanding))
    if r+s+w > p or p-r-s-w != outstanding:
        raise ValueError('Principal, recoveries, subsidy, write-off and outstanding do not reconcile.')
    # Each event is a complete replacement of the active ownership allocation.
    # History is required, even if the loan is fully recovered.
    active = None
    previous = None
    for event in ownership_history:
        effective = event['effective_from']
        if type(effective) is not date or (previous is not None and effective <= previous):
            raise ValueError('Ownership events must have unique increasing dates.')
        previous=effective
        shares={}
        for split in event['splits']:
            name=split['cost_center']
            if not isinstance(name,str) or not name.strip() or name in shares:
                raise ValueError('Invalid or duplicate cost centre.')
            pct=exact_decimal(split['percent'],'ownership percent',allow_zero=False)
            if pct>100 or pct!=pct.quantize(Decimal('.0001')):
                raise ValueError('Invalid ownership percentage.')
            shares[name]=pct
        if sum(shares.values(),Decimal(0))!=100:
            raise ValueError('Ownership must total 100%.')
        if effective<=as_of:
            active=shares
    if active is None:
        raise ValueError('No ownership evidence effective at settlement date.')
    # Largest remainder, stable ties by cost-centre key. Exact paise total.
    with localcontext() as ctx:
        ctx.prec=40
        raw={k:Decimal(outstanding)*pct/100 for k,pct in active.items()}
        allocated={k:int(n.to_integral_value(rounding=ROUND_DOWN)) for k,n in raw.items()}
        for k in sorted(raw,key=lambda k:(-(raw[k]-allocated[k]),k))[:outstanding-sum(allocated.values())]:
            allocated[k]+=1
    return dict(principal_paise=p,recovered_paise=r,subsidy_paise=s,writeoff_paise=w,
                remaining_to_recover_paise=outstanding,allocations=[dict(cost_center=k,percent=str(active[k]),amount_paise=allocated[k]) for k in sorted(active)],posting_authorized=False)
