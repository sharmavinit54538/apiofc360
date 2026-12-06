from decimal import Decimal
import pytest
from app.services.payroll.loan_schedule import exact_positive_money, installment_amount

@pytest.mark.parametrize("balance,emi,paid,total,expected", [
    ("100.00","33.33",0,3,"33.33"),
    ("66.67","33.33",1,3,"33.33"),
    ("33.34","33.33",2,3,"33.34"),
    ("33.32","33.34",2,3,"33.32"),
    ("10.00","33.33",1,3,"10.00"),
])
def test_emi_exact(balance,emi,paid,total,expected):
    assert installment_amount(balance,emi,paid,total)==Decimal(expected)

@pytest.mark.parametrize("balance,emi,paid,total",[("100","33.33",3,3),("100","33.33",2,3),("-1","3",0,3),("1","0",0,3),("1.001","1",0,3),("100","10",True,3)])
def test_invalid_or_balloon_held(balance,emi,paid,total):
    with pytest.raises(ValueError): installment_amount(balance,emi,paid,total)

@pytest.mark.parametrize("value",[True,"NaN","Infinity","0.001","0","-1","1000000000000.00"])
def test_invalid_principal(value):
    with pytest.raises(ValueError): exact_positive_money(value,"principal")
