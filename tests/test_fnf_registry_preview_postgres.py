"""Regression: consumed regular-payroll inputs must not be paid again in FnF preview.

Uses existing disposable PostgreSQL fixture; no production or gateway calls.
"""
import uuid

import pytest
from sqlalchemy import select

from app.models.payroll_models import VariableInput
from app.services.fnf_calculation_service import FnfCalculationService
from app.services.payroll.run_service import PayrollRunService
from test_financial_registry_postgres import registry_session, owned
from test_payroll_lock_arrears_ot_parallel import _seed_net_edge_run


@pytest.mark.asyncio
@pytest.mark.parametrize(('input_type', 'amount', 'breakup_key'), [
    ('bonus', 200000, 'bonus_paise'),
    ('deduction', 25000, 'other_deductions_paise'),
])
async def test_fnf_preview_excludes_regular_payroll_owned_sources(
    registry_session, input_type, amount, breakup_key,
):
    db = registry_session
    company, employee, period, run = await _seed_net_edge_run(
        db, gross_paise=4800000, arrear_adjustment_paise=50000,
    )
    employee_id, run_id, last_day = employee.id, run.id, period.end_date
    input_id = uuid.uuid4()
    db.add(VariableInput(
        id=input_id, company_id=company.id, employee_id=employee_id,
        period_id=period.id, type=input_type, amount_paise=amount,
        status='APPROVED', is_locked=False, description='FnF registry regression',
    ))
    await db.commit()
    calculator = FnfCalculationService(db)
    before = await calculator.calculate_settlement_for_employee(
        employee_id=employee_id, last_working_date=last_day,
    )
    assert before[breakup_key] == amount
    assert before['arrears_paise'] == 50000
    assert before['calculation_is_provisional'] is True
    assert not await owned(db, run_id)

    result = await PayrollRunService.execute_run_calculation(db, run_id)
    assert result.status == 'PROCESSED'
    claims = await owned(db, run_id)
    assert {s.source_type: s.amount_paise for s, r in claims} == {
        'ARREAR': 50000, 'VARIABLE_INPUT': amount,
    }
    assert all(r.status == 'CONSUMED' for s, r in claims)
    # A processed, not yet finalized, variable input is still approved/unlocked.
    row = (await db.execute(select(VariableInput).where(VariableInput.id == input_id))).scalar_one()
    assert row.status == 'APPROVED' and not row.is_locked

    after = await calculator.calculate_settlement_for_employee(
        employee_id=employee_id, last_working_date=last_day,
    )
    assert after[breakup_key] == 0
    assert after['arrears_paise'] == 0
    assert not any(x['id'] == str(input_id) for x in after['financial_sources'])
    held = [x for x in after['withheld_financial_sources'] if x['id'] == str(input_id)]
    assert len(held) == 1
    assert held[0]['reason'] == 'ALREADY_POSTED'
    assert held[0]['amount_paise'] == amount
    assert held[0]['payment_verified'] is False
    assert 'FINANCIAL_SOURCE_ALREADY_OWNED' in after['finalization_blockers']
    assert after['calculation_is_provisional'] is True
    assert len(await owned(db, run_id)) == 2  # Preview is not a new consumption.
