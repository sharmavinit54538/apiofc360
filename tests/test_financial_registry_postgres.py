"""Phase-one registry runtime assertions; only disposable migrated PostgreSQL."""
import os
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.models.payroll_models import PayrollFinancialSource, PayrollFinancialReservation
from app.services.payroll.financial_reconciliation_service import FinancialReconciliationService
from app.services.payroll.run_service import PayrollRunService
from payroll_migrated_db import migrated_session
from test_payroll_lock_arrears_ot_parallel import _seed_calculated_run, _seed_net_edge_run


@pytest.fixture
async def registry_session():
    url = make_url(os.environ['PAYROLL_POSTGRES_TEST_URL'])
    assert os.environ.get('PAYROLL_TEST_DISPOSABLE') == '1'
    assert url.host in {'localhost', '127.0.0.1', '::1'}
    assert url.database == 'payroll_verify_f0d28ca51a70'
    async with migrated_session() as session:
        assert await session.scalar(text('SELECT current_database()')) == url.database
        assert await session.scalar(text('SELECT version_num FROM alembic_version')) in {'20261206110000', '20261206120000', '20261206130000', '20261207100000', '20261207100001', '20261207100002'}
        yield session


async def owned(session, run_id):
    q = select(PayrollFinancialSource, PayrollFinancialReservation).join(
        PayrollFinancialReservation,
        PayrollFinancialReservation.financial_source_id == PayrollFinancialSource.id,
    ).where(PayrollFinancialReservation.payroll_run_id == run_id)
    return (await session.execute(q)).all()


@pytest.mark.asyncio
async def test_postgres_registry_consumed_and_duplicate_blocked(registry_session):
    db = registry_session
    company, employee, period, run = await _seed_calculated_run(db)
    rows = await owned(db, run.id)
    assert len(rows) == 1
    source, reservation = rows[0]
    assert source.source_type == 'ARREAR'
    assert source.company_id == company.id and source.employee_id == employee.id
    assert source.payroll_period_id == period.id
    assert source.amount_paise == 100000
    assert reservation.status == 'CONSUMED'
    assert reservation.consumed_amount_paise == 100000
    assert reservation.reserved_by == run.created_by
    assert reservation.consumed_at is not None
    with pytest.raises(HTTPException) as error:
        await FinancialReconciliationService.assert_source_unowned(
            db, company_id=company.id, employee_id=employee.id,
            source_type='ARREAR', source_id=source.source_id,
        )
    assert error.value.status_code == 409
    assert error.value.detail['code'] == 'FINANCIAL_SOURCE_OWNED'
    # Fresh idempotency key isolates the active-source uniqueness constraint.
    with pytest.raises(IntegrityError) as duplicate:
        async with db.begin_nested():
            db.add(PayrollFinancialReservation(
                id=uuid.uuid4(), company_id=company.id, employee_id=employee.id,
                financial_source_id=source.id, owner_type='PAYROLL_RUN',
                payroll_run_id=run.id, reserved_amount_paise=source.amount_paise,
                consumed_amount_paise=0, currency='INR', status='RESERVED',
                reserved_by=run.created_by, idempotency_key=uuid.uuid4().hex,
            ))
            await db.flush()
    assert 'uq_pfr_active_source' in str(duplicate.value)
    assert len(await owned(db, run.id)) == 1


@pytest.mark.asyncio
async def test_postgres_registry_failed_payroll_and_retry(registry_session):
    db = registry_session
    company, employee, period, run = await _seed_net_edge_run(
        db, gross_paise=100000, variable_deduction_paise=100000,
        loan_emi_paise=120000, arrear_adjustment_paise=50000,
    )
    company_id, employee_id, run_id = company.id, employee.id, run.id
    with pytest.raises(HTTPException) as failure:
        await PayrollRunService.execute_run_calculation(db, run_id)
    assert failure.value.status_code == 422
    await db.refresh(run)
    assert run.status == 'FAILED'
    assert run.validation_errors[0]['code'] == 'NEGATIVE_NET_PAY'
    assert not await owned(db, run_id)
    assert await db.scalar(select(func.count(PayrollFinancialSource.id)).where(
        PayrollFinancialSource.company_id == company_id,
        PayrollFinancialSource.employee_id == employee_id,
    )) == 0
    from app.models.payroll import AdvanceLoan
    from decimal import Decimal
    loan = (await db.execute(select(AdvanceLoan).where(
        AdvanceLoan.company_id == company_id, AdvanceLoan.employee_id == employee_id,
    ))).scalar_one()
    loan.emi_amount = Decimal('500.00')
    await db.commit()
    result = await PayrollRunService.retry_run(db, run_id)
    assert result.status == 'PROCESSED'
    rows = await owned(db, run_id)
    assert len(rows) == 2
    assert {source.source_type: source.amount_paise for source, _ in rows} == {
        'ARREAR': 50000, 'VARIABLE_INPUT': 100000,
    }
    assert all(r.status == 'CONSUMED' and r.consumed_amount_paise == s.amount_paise for s, r in rows)
