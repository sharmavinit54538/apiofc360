"""Pure snapshot and component guards; no database connection."""
from types import SimpleNamespace
import uuid
import pytest
from fastapi import HTTPException
from app.services.payroll.fnf_source_posting_service import FnfSourcePostingService as P
from test_fnf_workflow_snapshot_guards import snapshot


def ready():
    s = snapshot()
    s.settlement_breakup['financial_sources'] = [{
        'type': 'variable_input', 'id': str(uuid.uuid4()), 'period': str(uuid.uuid4()),
        'employee_id': str(s.employee_id), 'company_id': str(s.company_id),
        'amount_paise': 10000, 'status': 'APPROVED', 'updated_at': '',
    }]
    return s


def test_exact_manifest():
    s = ready()
    [entry] = P.parse_manifest(s)
    assert entry[0] == 'VARIABLE_INPUT' and entry[3] == 10000


@pytest.mark.parametrize('field,value', [
    ('calculation_is_provisional', True), ('finalization_blockers', ['TAX_REVIEW']),
    ('withheld_financial_sources', [{'reason': 'ALREADY_POSTED'}]),
])
def test_unreconciled_manifest_rejected(field, value):
    s = ready()
    s.settlement_breakup[field] = value
    with pytest.raises(HTTPException) as err:
        P.parse_manifest(s)
    assert err.value.detail['code'] == 'FNF_RECONCILIATION_REQUIRED'


@pytest.mark.parametrize('field,value', [
    ('type','leave_balance'), ('employee_id',str(uuid.uuid4())),
    ('company_id',str(uuid.uuid4())), ('period',None), ('amount_paise',True),
    ('amount_paise',0), ('amount_paise',2**63),
])
def test_invalid_source_rejected(field, value):
    s = ready()
    s.settlement_breakup['financial_sources'][0][field] = value
    with pytest.raises(HTTPException):
        P.parse_manifest(s)


def test_duplicate_source_rejected():
    s = ready()
    s.settlement_breakup['financial_sources'] *= 2
    with pytest.raises(HTTPException) as err:
        P.parse_manifest(s)
    assert err.value.detail['code'] == 'DUPLICATE_FINANCIAL_SOURCE'


@pytest.mark.parametrize('kind,typ,amount,field,result', [
    ('ARREAR','ATTENDANCE_RETRO',100,'arrears_paise',100),
    ('ARREAR','ATTENDANCE_RETRO',-100,'other_deductions_paise',100),
    ('VARIABLE_INPUT','bonus',100,'bonus_paise',100),
    ('VARIABLE_INPUT','deduction',100,'other_deductions_paise',100),
])
def test_exact_component_mapping(kind,typ,amount,field,result):
    assert P.component(kind,SimpleNamespace(type=typ,source=None),amount) == (field,result)


@pytest.mark.parametrize('typ,source,amount', [('reimbursement',None,100), ('bonus','PAYROLL_SYNC',100), ('deduction',None,-100)])
def test_derived_or_negative_variable_rejected(typ,source,amount):
    with pytest.raises(HTTPException):
        P.component('VARIABLE_INPUT',SimpleNamespace(type=typ,source=source),amount)
