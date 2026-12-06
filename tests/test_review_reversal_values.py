from decimal import Decimal
import pytest
from app.services.payroll.review_reversal_values import canonical, restoration


def test_exact_decimal_canonical():
    assert canonical(Decimal('5.2500')) == '5.25'
    assert canonical(Decimal('0.00')) == '0'
    assert canonical(None) is None


def test_restore_exact_leave_values():
    before={'used_days':'4.25','encashed_days':'0','balance_days':'7.5','encashable_days':'5.25'}
    after=dict(before,encashed_days='5.25',balance_days='2.25',encashable_days='0')
    assert restoration('LEAVE_ENCASHMENT',after,before,after)=={
        'encashed_days':Decimal('0'),'balance_days':Decimal('7.5'),'encashable_days':Decimal('5.25')}


def test_restore_loan_original_state():
    before={'outstanding_balance':'1000','installments_paid':0,'status':'ACTIVE','principal':'1000'}
    after=dict(before,outstanding_balance='0',installments_paid=1,status='CLOSED')
    assert restoration('LOAN_RECOVERY',after,before,after)=={
        'outstanding_balance':Decimal('1000'),'installments_paid':0,'status':'ACTIVE'}


@pytest.mark.parametrize('kind',['BONUS_AWARD','REIMBURSEMENT_CLAIM'])
def test_restore_award_state(kind):
    before={'status':'APPROVED','amount':'100'};after=dict(before,status='FNF_POSTED')
    assert restoration(kind,after,before,after)=={'status':'APPROVED'}


def test_stale_business_row_rejected():
    before={'status':'APPROVED','amount':'100'};after=dict(before,status='FNF_POSTED')
    with pytest.raises(ValueError): restoration('BONUS_AWARD',dict(after,amount='101'),before,after)


def test_unexpected_field_change_rejected():
    before={'status':'APPROVED','amount':'100'};after=dict(before,status='FNF_POSTED',amount='101')
    with pytest.raises(ValueError): restoration('BONUS_AWARD',after,before,after)
