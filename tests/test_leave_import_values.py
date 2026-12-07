import pytest
from app.services.payroll.leave_import_values import snapshots_match

BASE = {"company_id":"c", "employee_id":"e", "year":2026, "allocated_days":"20.00", "used_days":"2.00", "encashed_days":"0.00", "balance_days":"18.00", "encashable":True}

@pytest.mark.parametrize("patch",[{"allocated_days":"21"},{"encashed_days":"1"},{"company_id":"foreign"},{"balance_days":None},{"year":True},{"used_days":"NaN"},{"used_days":True},{"extra":"x"},{"encashable":1}])
def test_changed_snapshot_rejected(patch):
    assert not snapshots_match(BASE,dict(BASE,**patch))

def test_equal_decimal_formats():
    assert snapshots_match(BASE,dict(BASE,allocated_days="20",used_days="2.0"))

def test_legacy_snapshot_without_encashed_days():
    legacy = {k:v for k,v in BASE.items() if k != "encashed_days"}
    assert snapshots_match(BASE,legacy)
    assert not snapshots_match(dict(BASE,encashed_days="1"),legacy)

def test_missing_other_fields_rejected():
    assert not snapshots_match(BASE,{k:v for k,v in BASE.items() if k != "used_days"})
