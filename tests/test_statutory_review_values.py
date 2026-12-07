from datetime import date
from app.services.payroll.statutory_review_values import COMPONENTS,history_review

def review(history,assessed=None):
    return history_review(joining_date=date(2026,6,1),as_of=date(2026,8,1),current=dict.fromkeys(COMPONENTS,10),history=history,assessed=assessed)
def row(month): return dict(month=month,source_id=month,amounts=dict.fromkeys(COMPONENTS,100))
def test_full_match():
    r=review([row('2026-06'),row('2026-07')],dict.fromkeys(COMPONENTS,210)); assert all(x['status']=='MATCH' for x in r['lines']) and not r['payout_authorized']
def test_component_shortfall():
    r=review([row('2026-06'),row('2026-07')],dict(dict.fromkeys(COMPONENTS,210),PF=220));assert r['lines'][0]['delta_paise']==10 and r['lines'][0]['status']=='SHORTFALL'
def test_partial_history():
    r=review([row('2026-07')],dict.fromkeys(COMPONENTS,210));assert r['missing_months']==['2026-06'] and all(x['delta_paise'] is None for x in r['lines'])
def test_no_assessment_not_match():
    assert all(x['status']=='ASSESSMENT_REQUIRED' for x in review([row('2026-06'),row('2026-07')])['lines'])
def test_duplicate_and_unavailable_component():
    a=row('2026-06');a['amounts']['GRATUITY']=None
    r=review([a,row('2026-07')]);assert not next(x for x in r['lines'] if x['component']=='GRATUITY')['history_complete']
    r=review([a,a,row('2026-07')]);assert any(x.startswith('DUPLICATE') for x in r['issues'])
