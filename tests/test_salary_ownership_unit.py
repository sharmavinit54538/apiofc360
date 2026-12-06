"""Database-free checks of the shared salary lock key and month coverage."""
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from app.services.payroll.salary_ownership_service import SalaryOwnershipService as S


def test_month_key_canonical_and_tenant_scoped():
    tenant = uuid.uuid4()
    assert S.lock_key(tenant, date(2026, 9, 1)) == S.lock_key(tenant, date(2026, 9, 30))
    assert S.lock_key(tenant, date(2026, 9, 1)) != S.lock_key(tenant, date(2026, 10, 1))
    assert S.lock_key(tenant, date(2026, 9, 1)) != S.lock_key(uuid.uuid4(), date(2026, 9, 1))


def test_overlapping_period_and_label_month():
    assert S.lock_months(date(2026, 12, 20), date(2027, 1, 5), date(2026, 11, 1)) == [
        date(2026, 11, 1), date(2026, 12, 1), date(2027, 1, 1)]
    assert S.month_end(date(2024, 2, 1)) == date(2024, 2, 29)


@pytest.mark.parametrize("start,end", [(date(2026, 2, 1), date(2026, 1, 1)),
                                       (date(2024, 1, 1), date(2026, 1, 1))])
def test_invalid_coverage_rejected(start, end):
    with pytest.raises(HTTPException):
        S.lock_months(start, end)


@pytest.mark.parametrize("tenant", [None, uuid.UUID(int=0), "bad"])
def test_invalid_tenant_rejected(tenant):
    with pytest.raises(HTTPException) as error:
        S.lock_key(tenant, date(2026, 9, 1))
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_busy_lock_fails_closed():
    session = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
                              scalar=AsyncMock(side_effect=["read committed", False]))
    with pytest.raises(HTTPException) as error:
        await S.acquire(session, company_id=uuid.uuid4(), start=date(2026, 9, 1), end=date(2026, 9, 30))
    assert error.value.status_code == 409
    assert error.value.detail["code"] == "SALARY_OWNERSHIP_BUSY"
    assert session.scalar.await_count == 2


@pytest.mark.asyncio
async def test_repeatable_read_rejected_before_lock():
    session = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
                              scalar=AsyncMock(return_value="repeatable read"))
    with pytest.raises(HTTPException) as error:
        await S.acquire(session, company_id=uuid.uuid4(), start=date(2026, 9, 1), end=date(2026, 9, 30))
    assert error.value.status_code == 503
    assert session.scalar.await_count == 1
