from unittest.mock import AsyncMock
import pytest
from app.services.scheduled_job_guard import lock_key, try_job_lock


def test_stable_signed_lock_key():
    key = lock_key('accrual', 'company:employee')
    assert key == lock_key('accrual', 'company:employee')
    assert -(2**63) <= key < 2**63
    assert key != lock_key('accrual', 'company:other')
    assert key != lock_key('carry', 'company:employee')


@pytest.mark.parametrize('name,scope', [('', 'x'),('x',''),('x'*81,'a'),('x','a\x00b')])
def test_invalid_lock_identity(name, scope):
    with pytest.raises(ValueError):
        lock_key(name, scope)


@pytest.mark.asyncio
async def test_busy_returns_false_without_throwing():
    db = AsyncMock()
    db.scalar.return_value = False
    assert await try_job_lock(db, 'accrual', 'scope') is False
    db.scalar.assert_awaited_once()
