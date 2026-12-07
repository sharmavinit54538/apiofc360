from datetime import date
import pytest
from app.services.payroll.loan_ownership_review_values import reconcile

D=date(2026,12,1)
def event(day,*splits):
    return dict(effective_from=day,splits=[dict(cost_center=k,percent=p) for k,p in splits])
def args(**kw):
    return dict(dict(principal='1000',recovered='300',subsidy='0',written_off='0',recorded_outstanding='700',as_of=D,ownership_history=[event(date(2025,1,1),('A','100'))]),**kw)
def test_clean():
    r=reconcile(**args());assert r['remaining_to_recover_paise']==70000 and r['allocations'][0]['amount_paise']==70000

def test_subsidy_and_writeoff():
    r=reconcile(**args(subsidy='200',written_off='100',recorded_outstanding='400'));assert r['subsidy_paise']==20000 and r['writeoff_paise']==10000 and r['remaining_to_recover_paise']==40000

def test_transferred_rounding():
    r=reconcile(**args(principal='1000.01',recorded_outstanding='700.01',ownership_history=[event(date(2025,1,1),('A','100')),event(date(2026,1,1),('B','33.3333'),('C','66.6667'))]));assert sum(x['amount_paise'] for x in r['allocations'])==70001 and {x['cost_center'] for x in r['allocations']}=={'B','C'}

def test_already_recovered():
    assert reconcile(**args(recovered='1000',recorded_outstanding='0'))['remaining_to_recover_paise']==0

@pytest.mark.parametrize('kw',[{'recorded_outstanding':'699'},{'ownership_history':[]},{'ownership_history':[event(D,('A','99'))]},{'subsidy':'1000'}])
def test_bad_evidence(kw):
    with pytest.raises(ValueError): reconcile(**args(**kw))
