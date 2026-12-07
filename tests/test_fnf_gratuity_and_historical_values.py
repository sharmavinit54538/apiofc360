from datetime import date
from decimal import Decimal
from types import SimpleNamespace as NS
import uuid
import pytest
from app.services.payroll.fnf_gratuity_values import gratuity_estimate, service_years
from app.services.payroll.fnf_remaining_source_evidence import loan_evidence
from app.services.payroll.fnf_remaining_posting_values import loan_delta

@pytest.mark.parametrize('start,end,expected', [
    (date(2020,1,1),date(2025,7,1),(5,False)),
    (date(2020,1,1),date(2025,7,2),(5,True)),
    (date(2020,7,1),date(2026,1,1),(5,False)),
    (date(2020,7,1),date(2026,1,2),(5,True)),
    (date(2020,2,29),date(2025,2,28),(5,False)),
    (date(2020,8,31),date(2026,2,28),(5,False)),
    (date(2020,8,31),date(2026,3,1),(5,True)),
])
def test_calendar_service_years(start,end,expected):
    assert service_years(start,end)==expected

@pytest.mark.parametrize('end,employment,expected',[
    (date(2026,1,1),'FULL_TIME','0'),
    (date(2026,1,1),'FIXED_TERM','30000'),
    (date(2025,12,31),'FIXED_TERM','0'),
    (date(2026,1,1),'CONTRACT','0'),
    (date(2026,1,2),'FIXED_TERM','30082.19'),
])
def test_gratuity_estimate_fixed_term_boundary(end,employment,expected):
    assert gratuity_estimate(Decimal('42000'),Decimal('10000'),date(2025,1,1),end,
        employment_type=employment)==Decimal(expected)

@pytest.mark.parametrize('wage',[True,Decimal('-1'),Decimal('NaN'),Decimal('0.001')])
def test_invalid_gratuity_money(wage):
    with pytest.raises(ValueError): gratuity_estimate(wage,0,date(2010,1,1),date(2026,1,1))


def test_gratuity_cap_and_exact_anniversary():
    assert gratuity_estimate(Decimal('42000'),Decimal('10000'),date(2020,1,1),date(2025,1,1))==Decimal('150000')
    assert gratuity_estimate(Decimal('1000000'),Decimal('0'),date(2000,1,1),date(2026,1,1))==Decimal('2000000')
    with pytest.raises(ValueError): service_years(date(2026,1,1),date(2025,1,1))


def historical(**patch):
    return NS(**(dict(principal_amount=Decimal('1000'),outstanding_balance=Decimal('750'),
        emi_amount=Decimal('250'),installments_paid=1,total_installments=4,loan_type='LOAN',
        status='ACTIVE',approved_by=uuid.uuid4(),start_from_year=2026,start_from_month=8)|patch))


def prior(**patch):
    return NS(**(dict(id=uuid.uuid4(),period_year=2026,period_month=8,emi_amount=Decimal('250'),
        balance_after=Decimal('750'),status='DEDUCTED',pay_cycle_id=None,fnf_settlement_id=None)|patch))

@pytest.mark.parametrize('amount,partial,residual,status',[(75000,False,'0','CLOSED'),(12501,True,'624.99','ACTIVE')])
def test_historical_loan_recovery_delta(amount,partial,residual,status):
    row=historical(); installments=[prior()]; evidence=loan_evidence(row,installments)
    result=loan_delta(row,installments,evidence,amount,period=(2026,9),allow_partial=partial)
    assert result==dict(outstanding_balance=Decimal(residual),installments_paid=2,status=status)
    assert row.outstanding_balance==750 and evidence['payment_verified'] is False

@pytest.mark.parametrize('amount,partial,patch,inst_patch',[
    (12501,False,{},{}),(75001,True,{},{}),(True,True,{},{}),
    (12501,True,{'total_installments':2},{}),(75000,False,{}, {'period_month':9}),
    (75000,False,{}, {'period_month':7}),(75000,False,{}, {'fnf_settlement_id':uuid.uuid4()}),
    (75000,False,{}, {'balance_after':Decimal('740')}),
])
def test_historical_invalid_recovery(amount,partial,patch,inst_patch):
    row=historical(**patch); installments=[prior(**inst_patch)]
    with pytest.raises(ValueError): loan_delta(row,installments,loan_evidence(row,installments),amount,
        period=(2026,9),allow_partial=partial)
