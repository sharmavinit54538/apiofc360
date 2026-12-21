"""Regression tests confirming account lockout is completely disabled."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from app.core.exceptions import AppException
from app.core.redis_client import RedisClient, redis_client
from app.schemas.auth import LoginRequest
from app.services.auth_service import AuthService


def _make_auth_service(user: SimpleNamespace | None) -> tuple[AuthService, MagicMock, MagicMock]:
    session = MagicMock()
    empty_res = MagicMock()
    empty_scalars = MagicMock()
    empty_scalars.first.return_value = None
    empty_res.scalars.return_value = empty_scalars
    empty_res.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=empty_res)
    session.commit = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()

    auth_repo = MagicMock()
    auth_repo.get_user_by_identifier = AsyncMock(return_value=user)
    auth_repo.record_failed_login_db = AsyncMock()
    auth_repo.reset_failed_logins_db = AsyncMock()
    auth_repo.update_login_audit = AsyncMock()

    email_service = MagicMock()
    token_service = MagicMock()
    token_service.generate_auth_tokens = AsyncMock(return_value=("access-tok", "refresh-tok", 1800))

    svc = AuthService(
        session=session,
        auth_repository=auth_repo,
        email_service=email_service,
        token_service=token_service,
    )
    return svc, auth_repo, session


@pytest.mark.asyncio
async def test_redis_client_lockout_disabled():
    client = RedisClient()
    await client.set("lockout:id:user@example.com", "9999999999", ttl_seconds=900)
    await client.set("lockout:ip:127.0.0.1", "9999999999", ttl_seconds=900)

    assert await client.is_account_locked("user@example.com", "127.0.0.1") == (False, 0)
    assert await client.record_failed_login("user@example.com", "127.0.0.1") == (0, False, 0)

    await client.clear_failed_logins("user@example.com", "127.0.0.1")
    assert await client.get("lockout:id:user@example.com") is None
    assert await client.get("lockout:ip:127.0.0.1") is None


@pytest.mark.asyncio
async def test_login_never_locks_out_after_repeated_failures_and_clears_legacy_lock():
    user = SimpleNamespace(
        id=uuid.uuid4(),
        email="employee@company.com",
        name="Test Employee",
        role="employee",
        company_id=uuid.uuid4(),
        password_hash="hashed-password",
        is_verified=True,
        is_active=True,
        account_status="ACTIVE",
        locked_until=datetime.now(timezone.utc) + timedelta(hours=2),
        failed_login_attempts=10,
        last_login_device=None,
    )
    svc, auth_repo, _ = _make_auth_service(user)

    with (
        patch("app.services.auth_service.verify_password_async", new=AsyncMock(return_value=False)),
        patch.object(redis_client, "clear_failed_logins", new=AsyncMock()) as clear_mock,
    ):
        for _ in range(10):
            with pytest.raises(AppException) as exc_info:
                await svc.login(
                    LoginRequest(identifier="employee@company.com", password="WrongPassword!"),
                    ip_address="127.0.0.1",
                )
            assert exc_info.value.status_code == 401
            assert exc_info.value.message == "Invalid email or password."

    auth_repo.record_failed_login_db.assert_not_awaited()

    with (
        patch("app.services.auth_service.verify_password_async", new=AsyncMock(return_value=True)),
        patch.object(redis_client, "clear_failed_logins", new=AsyncMock()) as clear_mock,
    ):
        logged_user, access_tok, refresh_tok, expires_in, requires_ver = await svc.login(
            LoginRequest(identifier="employee@company.com", password="CorrectPassword!"),
            ip_address="127.0.0.1",
        )

    assert logged_user.id == user.id
    assert access_tok == "access-tok"
    assert refresh_tok == "refresh-tok"
    assert expires_in == 1800
    assert requires_ver is False
    clear_mock.assert_awaited_once_with("employee@company.com", "127.0.0.1")
    auth_repo.reset_failed_logins_db.assert_awaited_once_with(user.id)


@pytest.mark.asyncio
async def test_unknown_user_never_triggers_account_lockout():
    svc, auth_repo, _ = _make_auth_service(None)

    with patch("app.services.auth_service.verify_password_async", new=AsyncMock(return_value=False)):
        for _ in range(10):
            with pytest.raises(AppException) as exc_info:
                await svc.login(
                    LoginRequest(identifier="missing@company.com", password="WrongPassword!"),
                    ip_address="127.0.0.1",
                )
            assert exc_info.value.status_code == 401
            assert exc_info.value.message == "Invalid email or password."

    auth_repo.record_failed_login_db.assert_not_awaited()
