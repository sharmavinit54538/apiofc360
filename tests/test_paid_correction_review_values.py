from uuid import uuid4
import pytest
from app.services.payroll.paid_correction_review_values import plan

@pytest.fixture
def args():
    return dict(company_id=uuid4(),original_id=uuid4(),employee_id=uuid4(),paid_amount='100.01',corrected_amount='0',original_status='PAID',immutable=True,reason='Synthetic correction')

def test_simple(args):
    r=plan(**args);assert r['accounting_net_paise']==0 and r['actual_paid_paise']==10001 and not r['posting_authorized']
    assert r['entries'][1]['amount_paise']==-10001

def test_corrected(args):
    r=plan(**dict(args,corrected_amount='90.01'));assert r['accounting_net_paise']==9001 and r['overpayment_review_paise']==1000
    assert len({e['correction_group_id'] for e in r['entries']})==1
    assert r['entries']==plan(**dict(args,corrected_amount='90.01'))['entries']

def test_duplicate(args):
    with pytest.raises(ValueError,match='ALREADY_REVERSED'): plan(**args,prior_reversal_ids=[args['original_id']])

@pytest.mark.parametrize('override',[{'original_status':'PAYMENT_PENDING'},{'immutable':False},{'paid_amount':'0'},{'reason':''}])
def test_unverified(args,override):
    with pytest.raises(ValueError): plan(**dict(args,**override))
