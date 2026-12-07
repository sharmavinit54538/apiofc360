from decimal import Decimal
import pytest
from app.services.payroll.legacy_projection_values import amounts


def test_exact_minor_units_win_and_advance_not_doubled():
    row=amounts(dict(pending_salary_paise=10001,prorated_salary_paise=10002,arrears_paise=300,
        pending_salary=99999,incentives_paise=420,notice_payout_paise=101,
        total_loan_recovery_paise=7500,salary_advance_recovery_paise=2500,loan_recovery_paise=5000,
        statutory_pf_paise=1200,statutory_esi_paise=200,professional_tax_paise=100,
        tds_paise=300,other_deductions_paise=200,bonus_paise=20001,bonus=0))
    assert row['pending_salary']==Decimal('203.03')
    assert row['incentives']==Decimal('5.21')
    assert row['loan_recovery']==Decimal('75')
    assert row['other_deductions']==Decimal('20')
    assert row['bonus']==Decimal('200.01')


def test_old_display_snapshot_preserved():
    row=amounts(dict(pending_salary='122.25',loan_recovery='30.00',statutory_pf='1.23'))
    assert row['pending_salary']==Decimal('122.25') and row['loan_recovery']==Decimal('30')
    assert row['other_deductions']==Decimal('1.23')


@pytest.mark.parametrize('data',[{'bonus_paise':True},{'bonus_paise':1.1},{'bonus':'NaN'},{'bonus':'0.001'}])
def test_invalid_money_rejected(data):
    with pytest.raises(ValueError): amounts(data)
