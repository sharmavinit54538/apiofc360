from datetime import date
from uuid import uuid4
import pytest
from app.services.payroll.encashment_review_values import quote, scheduled_quote

@pytest.fixture
def args():
    return dict(company_id=uuid4(),balance_id=uuid4(),cycle=uuid4(),trigger_date=date(2026,12,31),as_of=date(2026,12,31),remaining='12',cap='20',threshold='2',eligible=True,monthly='60000',divisor=30)

def test_normal(args):
    r=scheduled_quote(**args)
    assert r['eligible_days']=='10.00' and r['amount_paise']==2000000 and not r['posting_authorized']

def test_cap(args):
    r=scheduled_quote(**dict(args,cap='5.25'))
    assert r['eligible_days']=='5.25' and r['amount_paise']==1050000

def test_existing_key(args):
    r=scheduled_quote(**args)
    assert scheduled_quote(**args,existing_keys=[r['posting_key']])['status']=='ALREADY_POSTED_EVIDENCE'

@pytest.mark.parametrize('overrides',[{'remaining':'2'},{'eligible':False},{'as_of':date(2026,12,30)}])
def test_no_earning(args,overrides):
    assert scheduled_quote(**dict(args,**overrides))['amount_paise']==0

@pytest.mark.parametrize('days,wage,divisor',[('1',None,30),('1','0',30),('1.001','100',30),('1','100',0)])
def test_invalid(days,wage,divisor):
    with pytest.raises(ValueError): quote(days,wage,divisor)
