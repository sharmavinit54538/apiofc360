"""Comprehensive PostgreSQL + Redis integration tests for public contact, feedback, testimonials, and Super Admin APIs."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
import subprocess
import sys
import uuid
from typing import Any, Dict

import httpx
import pytest
import pytest_asyncio
from alembic.config import Config
from alembic.script import ScriptDirectory
from dotenv import dotenv_values
from sqlalchemy import delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.rate_limiter import rate_limiter
from app.core.readiness import inspect_schema_drift
from app.core.redis_client import redis_client
from app.core.security import create_access_token
from app.db.base import tenant_id_ctx
from app.db.database import get_asyncpg_connection, get_db_session
from app.main import app
from app.models.audit_log import AuditLog
from app.models.company import Company
from app.models.public_engagement import ContactLead, Feedback
from app.models.user import OFFICIAL_SUPER_ADMIN_EMAIL, User, UserRole

TEST_DB_NAME = os.environ.get("TEST_PUBLIC_ENGAGEMENT_DB_NAME", "ofc360_public_contact_test")
_DB_BOOTSTRAPPED = False


def _build_test_db_url() -> str:
    env_vals = dotenv_values(".env")
    raw_url = os.environ.get("DATABASE_URL") or env_vals.get("DATABASE_URL") or settings.DATABASE_URL
    parsed = make_url(raw_url)
    if parsed.database == "equnixsphere_prod" or TEST_DB_NAME == "equnixsphere_prod":
        return str(parsed.set(database=TEST_DB_NAME).render_as_string(hide_password=False))
    return str(parsed.set(database=TEST_DB_NAME).render_as_string(hide_password=False))


async def _ensure_test_database_ready(*, force_migrate: bool = False) -> str:
    """Create or migrate isolated test database to Alembic head without touching production."""
    global _DB_BOOTSTRAPPED
    test_db_url = _build_test_db_url()
    parsed = make_url(test_db_url)
    assert parsed.database == TEST_DB_NAME and TEST_DB_NAME != "equnixsphere_prod"

    if _DB_BOOTSTRAPPED and not force_migrate:
        return test_db_url

    admin_conn = await get_asyncpg_connection()
    try:
        exists = await admin_conn.fetchval(
            "SELECT 1 FROM pg_database WHERE datname = $1",
            TEST_DB_NAME,
        )
        if not exists:
            has_template = await admin_conn.fetchval(
                "SELECT 1 FROM pg_database WHERE datname = 'ofc360_billing_existing_test'"
            )
            if has_template:
                await admin_conn.execute(
                    f"CREATE DATABASE {TEST_DB_NAME} TEMPLATE ofc360_billing_existing_test"
                )
            else:
                await admin_conn.execute(f"CREATE DATABASE {TEST_DB_NAME}")
    finally:
        await admin_conn.close()

    env = dict(os.environ)
    env["DATABASE_URL"] = test_db_url
    env["POSTGRES_DB"] = TEST_DB_NAME
    res = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Alembic upgrade head failed:\n{res.stdout}\n{res.stderr}"
    _DB_BOOTSTRAPPED = True
    return test_db_url


@pytest.fixture(autouse=True)
def _isolate_test_state(monkeypatch):
    test_db_url = _build_test_db_url()
    monkeypatch.setenv("POSTGRES_DB", TEST_DB_NAME)
    monkeypatch.setenv("DATABASE_URL", test_db_url)
    monkeypatch.setattr(settings, "POSTGRES_DB", TEST_DB_NAME)
    monkeypatch.setattr(settings, "DATABASE_URL", test_db_url)
    monkeypatch.setattr(settings, "CONTACT_NOTIFY_EMAIL", "")
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "")
    monkeypatch.setattr(settings, "USE_CELERY", False)
    rate_limiter.reset()
    tenant_id_ctx.set(None)
    yield
    rate_limiter.reset()
    tenant_id_ctx.set(None)


@pytest_asyncio.fixture
async def api_env(monkeypatch):
    """Provide real PostgreSQL session override, seeded actors, and httpx AsyncClient."""
    test_db_url = await _ensure_test_database_ready()
    test_engine = create_async_engine(test_db_url, poolclass=NullPool)
    SessionMaker = async_sessionmaker(test_engine, expire_on_commit=False, class_=AsyncSession)

    async def override_get_db():
        async with SessionMaker() as session:
            try:
                yield session
                if session.in_transaction():
                    await session.commit()
            except Exception:
                if session.in_transaction():
                    await session.rollback()
                raise

    app.dependency_overrides[get_db_session] = override_get_db

    # Ensure Redis is disconnected by default so unit-like tests are deterministic;
    # Redis-specific tests explicitly connect & flush their test keys.
    was_connected = redis_client._connected
    if was_connected:
        await redis_client.disconnect()

    suffix = uuid.uuid4().hex[:8]
    company_id = uuid.uuid4()

    def _phone(seed: int) -> str:
        base = int(uuid.uuid4().int % 899_999_999) + 100_000_000
        return f"{(seed % 9) + 1}{base}"[:10]

    async with SessionMaker() as s:
        await s.execute(delete(Feedback))
        await s.execute(delete(ContactLead))
        await s.execute(delete(AuditLog).where(AuditLog.entity_type == "Feedback"))

        company = Company(id=company_id, name=f"PublicTestCo {suffix}")
        s.add(company)
        await s.flush()

        sa_user = (
            await s.execute(
                select(User)
                .where(User.email == OFFICIAL_SUPER_ADMIN_EMAIL)
                .execution_options(bypass_tenant=True)
            )
        ).scalar_one_or_none()
        if sa_user is None:
            sa_user = User(
                id=uuid.uuid4(),
                company_id=None,
                name="Platform Super Admin",
                email=OFFICIAL_SUPER_ADMIN_EMAIL,
                phone=_phone(9),
                password_hash="x",
                role=UserRole.SUPER_ADMIN,
                account_status="ACTIVE",
                is_active=True,
                is_verified=True,
            )
            s.add(sa_user)
        else:
            sa_user.is_active = True
            sa_user.is_deleted = False
            sa_user.is_verified = True
            sa_user.account_status = "ACTIVE"

        hr_user = User(
            id=uuid.uuid4(),
            company_id=company_id,
            name="HR Admin",
            email=f"hr_{suffix}@test.local",
            phone=_phone(1),
            password_hash="x",
            role=UserRole.HR_ADMIN,
            account_status="ACTIVE",
            is_active=True,
            is_verified=True,
        )
        emp_user = User(
            id=uuid.uuid4(),
            company_id=company_id,
            name="Employee User",
            email=f"emp_{suffix}@test.local",
            phone=_phone(2),
            password_hash="x",
            role=UserRole.EMPLOYEE,
            account_status="ACTIVE",
            is_active=True,
            is_verified=True,
        )
        mgr_user = User(
            id=uuid.uuid4(),
            company_id=company_id,
            name="Manager User",
            email=f"mgr_{suffix}@test.local",
            phone=_phone(3),
            password_hash="x",
            role=UserRole.MANAGER,
            account_status="ACTIVE",
            is_active=True,
            is_verified=True,
        )
        s.add_all([hr_user, emp_user, mgr_user])
        await s.commit()

    def _token(user: User, role_override: str | None = None) -> str:
        role_val = role_override or (user.role.value if hasattr(user.role, "value") else str(user.role))
        return create_access_token(
            str(user.id),
            claims={
                "role": role_val,
                "company_id": str(user.company_id) if user.company_id else None,
                "email": user.email,
            },
        )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield {
            "client": client,
            "SessionMaker": SessionMaker,
            "engine": test_engine,
            "sa_user": sa_user,
            "tokens": {
                "super_admin": _token(sa_user),
                "hr_admin": _token(hr_user),
                "employee": _token(emp_user),
                "manager": _token(mgr_user),
                "spoofed_sa": _token(hr_user, role_override="super_admin"),
            },
        }

    app.dependency_overrides.clear()
    async with SessionMaker() as cleanup:
        await cleanup.execute(delete(Feedback))
        await cleanup.execute(delete(ContactLead))
        await cleanup.commit()
    await test_engine.dispose()


def _valid_contact(**overrides: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "name": "  Aarav Mehta  ",
        "email": "  AARAV@Company.com ",
        "company": "  Acme India Pvt Ltd  ",
        "team_size": "  51-200  ",
        "message": "  Interested in a product demo for payroll.  ",
        "website_url": "",
    }
    payload.update(overrides)
    return payload


def _valid_feedback(**overrides: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "name": "  Priya Nair  ",
        "email": "  Priya@Example.com  ",
        "company": "  FinServe Ltd  ",
        "rating": 5,
        "message": "  Payroll and attendance automation saved our team hours every week.  ",
        "publish_consent": True,
        "source": "website",
        "website_url": "   ",
    }
    payload.update(overrides)
    return payload


# ── 1. Validation, Trimming & DB Constraints ──────────────────────────────────


@pytest.mark.asyncio
async def test_contact_validation_trimming_and_empty_to_null(api_env, monkeypatch):
    client: httpx.AsyncClient = api_env["client"]
    SessionMaker = api_env["SessionMaker"]
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/32")

    # Valid contact with empty company and whitespace team_size -> stored as NULL
    resp = await client.post(
        "/api/public/contact",
        json=_valid_contact(company="   ", team_size=""),
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["success"] is True
    assert body["id"]
    lead_id = uuid.UUID(body["id"])

    async with SessionMaker() as s:
        row = await s.get(ContactLead, lead_id)
        assert row is not None
        assert row.name == "Aarav Mehta"
        assert row.email == "aarav@company.com"
        assert row.company is None
        assert row.team_size is None
        assert row.message == "Interested in a product demo for payroll."
        assert row.status == "new"

    # Invalid cases -> 422 with {success: false, message, code}
    invalid_cases = [
        _valid_contact(name="   "),
        _valid_contact(name="a" * 101),
        _valid_contact(email="not-an-email"),
        _valid_contact(email="  "),
        _valid_contact(company="c" * 151),
        _valid_contact(team_size="t" * 51),
        _valid_contact(message="   "),
        _valid_contact(message="m" * 2001),
    ]
    for idx, bad_payload in enumerate(invalid_cases):
        bad_resp = await client.post(
            "/api/public/contact",
            json=bad_payload,
            headers={"X-Forwarded-For": f"198.51.100.{10 + idx}"},
        )
        assert bad_resp.status_code == 422, f"Expected 422 for case {idx}, got {bad_resp.status_code}"
        err = bad_resp.json()
        assert err["success"] is False
        assert isinstance(err["message"], str) and err["message"]
        assert err["code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_feedback_validation_trimming_and_db_checks(api_env, monkeypatch):
    client: httpx.AsyncClient = api_env["client"]
    SessionMaker = api_env["SessionMaker"]
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/32")

    resp = await client.post(
        "/api/public/feedback",
        json=_valid_feedback(company="   ", publish_consent=False),
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["success"] is True
    assert body["id"]

    async with SessionMaker() as s:
        row = await s.get(Feedback, uuid.UUID(body["id"]))
        assert row is not None
        assert row.name == "Priya Nair"
        assert row.email == "priya@example.com"
        assert row.company is None
        assert row.rating == 5
        assert row.publish_consent is False
        assert row.source == "website"
        assert row.status == "new"

    invalid_cases = [
        _valid_feedback(name="  "),
        _valid_feedback(name="n" * 101),
        _valid_feedback(email="bad-email"),
        _valid_feedback(company="c" * 151),
        _valid_feedback(rating=0),
        _valid_feedback(rating=6),
        _valid_feedback(rating=4.5),
        _valid_feedback(rating=True),
        _valid_feedback(message="  too short  "),  # 9 chars after trim
        _valid_feedback(message="x" * 1001),
        _valid_feedback(source="app"),
        _valid_feedback(source=""),
    ]
    for idx, bad_payload in enumerate(invalid_cases):
        bad_resp = await client.post(
            "/api/public/feedback",
            json=bad_payload,
            headers={"X-Forwarded-For": f"198.51.100.{50 + idx}"},
        )
        assert bad_resp.status_code == 422, f"Expected 422 for case {idx}: {bad_resp.text}"
        err = bad_resp.json()
        assert err["success"] is False
        assert isinstance(err["message"], str) and err["message"]
        assert err["code"] == "VALIDATION_ERROR"

    # Direct DB check constraints
    for bad_fields in (
        {"rating": 0, "source": "website", "status": "new"},
        {"rating": 6, "source": "website", "status": "new"},
        {"rating": 5, "source": "other", "status": "new"},
        {"rating": 5, "source": "website", "status": "pending"},
    ):
        async with SessionMaker() as s:
            s.add(
                Feedback(
                    name="DB Check",
                    email="dbcheck@example.com",
                    message="Testing database check constraints.",
                    **bad_fields,
                )
            )
            with pytest.raises(IntegrityError):
                await s.commit()
            await s.rollback()


# ── 2. Honeypot ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_honeypot_blocks_storage_and_returns_201_null_id(api_env, monkeypatch):
    client: httpx.AsyncClient = api_env["client"]
    SessionMaker = api_env["SessionMaker"]
    monkeypatch.setattr(settings, "CONTACT_NOTIFY_EMAIL", "notify@ofc360.com")

    sent_emails: list[dict[str, Any]] = []

    async def fake_send(**kwargs):
        sent_emails.append(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr("app.api.public.dispatch_send_email", fake_send)

    c_resp = await client.post(
        "/api/public/contact",
        json=_valid_contact(website_url="https://spam-bot.example"),
    )
    assert c_resp.status_code == 201
    assert c_resp.json() == {"success": True, "id": None}

    f_resp = await client.post(
        "/api/public/feedback",
        json=_valid_feedback(website_url="bot-filled-value"),
    )
    assert f_resp.status_code == 201
    assert f_resp.json() == {"success": True, "id": None}

    assert sent_emails == []
    async with SessionMaker() as s:
        leads = (await s.execute(select(ContactLead))).scalars().all()
        fbs = (await s.execute(select(Feedback))).scalars().all()
        assert leads == []
        assert fbs == []


# ── 3. Rate Limiting (429), Redis Sliding Window & Trusted Proxy IP ───────────


@pytest.mark.asyncio
async def test_rate_limit_429_per_ip_per_endpoint_and_trusted_proxy_memory(api_env, monkeypatch):
    client: httpx.AsyncClient = api_env["client"]
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/32")

    # Send 5 contact requests from client IP 203.0.113.10 via trusted proxy (spoofed leftmost IP ignored)
    for i in range(5):
        r = await client.post(
            "/api/public/contact",
            json=_valid_contact(),
            headers={"X-Forwarded-For": f"10.20.30.{i}, 203.0.113.10"},
        )
        assert r.status_code == 201

    # 6th request from same trusted X-Forwarded-For hop -> 429
    r6 = await client.post(
        "/api/public/contact",
        json=_valid_contact(),
        headers={"X-Forwarded-For": "9.9.9.9, 203.0.113.10"},
    )
    assert r6.status_code == 429
    err = r6.json()
    assert err["success"] is False
    assert isinstance(err["message"], str) and err["message"]
    assert err["code"] == "RATE_LIMIT_EXCEEDED"
    assert "Retry-After" in r6.headers

    # Same IP can still post to /feedback (independent per-endpoint limit)
    fb1 = await client.post(
        "/api/public/feedback",
        json=_valid_feedback(),
        headers={"X-Forwarded-For": "203.0.113.10"},
    )
    assert fb1.status_code == 201

    # Different client IP behind same proxy can post to /contact
    c_other = await client.post(
        "/api/public/contact",
        json=_valid_contact(),
        headers={"X-Forwarded-For": "203.0.113.11"},
    )
    assert c_other.status_code == 201

    # Hit 429 on /feedback after 5 requests from 203.0.113.10
    for _ in range(4):
        assert (
            await client.post(
                "/api/public/feedback",
                json=_valid_feedback(),
                headers={"X-Forwarded-For": "203.0.113.10"},
            )
        ).status_code == 201
    fb6 = await client.post(
        "/api/public/feedback",
        json=_valid_feedback(),
        headers={"X-Forwarded-For": "203.0.113.10"},
    )
    assert fb6.status_code == 429
    assert fb6.json()["code"] == "RATE_LIMIT_EXCEEDED"


@pytest.mark.asyncio
async def test_rate_limit_429_with_live_redis_and_window_ttl(api_env, monkeypatch):
    """Verify rate limiting uses Redis sliding window with a 600s (10 min) window when Redis is connected."""
    client: httpx.AsyncClient = api_env["client"]
    connected = await redis_client.connect()
    if not connected:
        pytest.skip("Local Redis is unavailable")

    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/32")
    ip = f"198.51.100.{(uuid.uuid4().int % 200) + 10}"
    redis_key = f"ratelimit:public_contact:ip:{ip}"
    await redis_client.delete(redis_key)

    try:
        for _ in range(5):
            r = await client.post(
                "/api/public/contact",
                json=_valid_contact(),
                headers={"X-Forwarded-For": ip},
            )
            assert r.status_code == 201

        r6 = await client.post(
            "/api/public/contact",
            json=_valid_contact(),
            headers={"X-Forwarded-For": ip},
        )
        assert r6.status_code == 429
        assert r6.json()["code"] == "RATE_LIMIT_EXCEEDED"
        retry_after = int(r6.headers["Retry-After"])
        assert 590 <= retry_after <= 600
        count = await redis_client._redis.zcard(redis_key)
        assert count == 5
    finally:
        await redis_client.delete(redis_key)
        await redis_client.disconnect()


# ── 4. Background Contact Notification Email & Privacy (No PII Logged) ────────


@pytest.mark.asyncio
async def test_contact_notification_email_and_no_pii_logging(api_env, monkeypatch, caplog, capsys):
    client: httpx.AsyncClient = api_env["client"]
    SessionMaker = api_env["SessionMaker"]
    caplog.set_level(logging.DEBUG)

    secret_name = "Zoe Confidential"
    secret_email = "zoe.secret@privatecorp.com"
    secret_message = "TopSecretInquiryString987654"
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/32")

    # 1) When CONTACT_NOTIFY_EMAIL is unset -> no email sent, returns 201
    calls: list[dict[str, Any]] = []

    async def capture_send(**kwargs):
        calls.append(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr("app.api.public.dispatch_send_email", capture_send)
    r_unset = await client.post(
        "/api/public/contact",
        json=_valid_contact(name=secret_name, email=secret_email, message=secret_message),
        headers={"X-Forwarded-For": "198.51.100.201"},
    )
    assert r_unset.status_code == 201
    assert calls == []

    # 2) When CONTACT_NOTIFY_EMAIL is set -> background email sent
    monkeypatch.setattr(settings, "CONTACT_NOTIFY_EMAIL", "sales@ofc360.com")
    r_set = await client.post(
        "/api/public/contact",
        json=_valid_contact(name=secret_name, email=secret_email, message=secret_message),
        headers={"X-Forwarded-For": "198.51.100.202"},
    )
    assert r_set.status_code == 201
    assert len(calls) == 1
    assert calls[0]["to_email"] == "sales@ofc360.com"
    assert calls[0]["suppress_dev_body_log"] is True
    assert secret_name in calls[0]["html_body"]
    assert secret_email in calls[0]["html_body"]
    assert secret_message in calls[0]["html_body"]

    # 3) When background email sending fails -> still returns 201 and stores lead
    async def failing_send(**kwargs):
        raise RuntimeError("SMTP server unreachable")

    monkeypatch.setattr("app.api.public.dispatch_send_email", failing_send)
    r_fail = await client.post(
        "/api/public/contact",
        json=_valid_contact(name=secret_name, email=secret_email, message=secret_message),
        headers={"X-Forwarded-For": "198.51.100.203"},
    )
    assert r_fail.status_code == 201
    assert r_fail.json()["success"] is True
    assert r_fail.json()["id"] is not None

    async with SessionMaker() as s:
        stored = await s.get(ContactLead, uuid.UUID(r_fail.json()["id"]))
        assert stored is not None

    # 4) Trigger 422 on both endpoints with PII values -> ensure NO PII in logs/stdout
    await client.post(
        "/api/public/contact",
        json={"name": secret_name, "email": "invalid-email", "message": secret_message},
    )
    await client.post(
        "/api/public/feedback",
        json={"name": secret_name, "email": secret_email, "rating": 9, "message": "short", "source": "website"},
    )

    captured = capsys.readouterr()
    combined_logs = caplog.text + "\n" + captured.out + "\n" + captured.err
    assert secret_name not in combined_logs
    assert secret_email not in combined_logs
    assert secret_message not in combined_logs


# ── 5. CORS Confirmation ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cors_allows_website_origins(api_env):
    client: httpx.AsyncClient = api_env["client"]
    for origin in ("https://ofc360.com", "https://www.ofc360.com"):
        pre = await client.options(
            "/api/public/contact",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type",
            },
        )
        assert pre.status_code in (200, 204)
        assert pre.headers.get("access-control-allow-origin") == origin

        get_resp = await client.get("/api/public/testimonials", headers={"Origin": origin})
        assert get_resp.status_code == 200
        assert get_resp.headers.get("access-control-allow-origin") == origin


# ── 6. Testimonials Visibility, Privacy & Ordering ────────────────────────────


@pytest.mark.asyncio
async def test_testimonials_filter_consent_approval_limit_and_no_emails(api_env):
    client: httpx.AsyncClient = api_env["client"]
    SessionMaker = api_env["SessionMaker"]

    # Empty DB returns empty items, no sample rows, no {success, data} wrapper
    empty_resp = await client.get("/api/public/testimonials")
    assert empty_resp.status_code == 200
    assert empty_resp.json() == {"items": []}

    now = datetime.now(timezone.utc)
    async with SessionMaker() as s:
        # Should NEVER appear:
        s.add_all([
            Feedback(
                name="Rejected Consented",
                email="hidden2@example.com",
                company="HiddenCo",
                rating=2,
                message="Rejected feedback must never appear in testimonials.",
                publish_consent=True,
                source="website",
                status="rejected",
                created_at=now,
            ),
            Feedback(
                name="Approved No Consent",
                email="hidden3@example.com",
                company="HiddenCo",
                rating=5,
                message="Approved but publish_consent is false so stay hidden.",
                publish_consent=False,
                source="website",
                status="approved",
                created_at=now,
            ),
            Feedback(
                name="New No Consent",
                email="hidden4@example.com",
                company="HiddenCo",
                rating=4,
                message="New and publish_consent is false so stay hidden.",
                publish_consent=False,
                source="website",
                status="new",
                created_at=now,
            ),
        ])
        # Add 15 consented rows (mix of new and approved) to verify auto-publish + newest 12 limit
        for i in range(15):
            s.add(
                Feedback(
                    name=f"Happy Customer {i:02d}",
                    email=f"cust{i:02d}@secret-domain.test",
                    company=f"Corp {i:02d}" if i % 2 == 0 else None,
                    rating=5 if i % 2 == 0 else 4,
                    message=f"Awesome platform review number {i:02d}!",
                    publish_consent=True,
                    source="website",
                    status="new" if i >= 12 else "approved",
                    created_at=now - timedelta(minutes=20 - i),
                )
            )
        await s.commit()

    resp = await client.get("/api/public/testimonials")
    assert resp.status_code == 200
    data = resp.json()
    assert set(data.keys()) == {"items"}
    items = data["items"]
    assert len(items) == 12
    # Newest 12 should be i = 14 down to 3
    assert [it["name"] for it in items] == [f"Happy Customer {i:02d}" for i in range(14, 2, -1)]
    for it in items:
        assert set(it.keys()) == {"id", "name", "company", "rating", "message"}
        assert "email" not in it
        assert "secret-domain.test" not in str(it)


# ── 7. Super Admin RBAC (401/403) & Endpoints 4-6 ─────────────────────────────


@pytest.mark.asyncio
async def test_super_admin_rbac_401_403_on_endpoints_4_to_6(api_env):
    client: httpx.AsyncClient = api_env["client"]
    fake_id = str(uuid.uuid4())

    endpoints = [
        ("GET", "/api/v1/super-admin/feedback", None),
        ("PATCH", f"/api/v1/super-admin/feedback/{fake_id}", {"status": "approved"}),
        ("GET", "/api/v1/super-admin/leads", None),
    ]

    # Unauthenticated -> 401
    for method, url, payload in endpoints:
        r = await client.request(method, url, json=payload)
        assert r.status_code == 401
        err = r.json()
        assert err["success"] is False
        assert err["code"] == "UNAUTHORIZED"

    # Non-super-admin roles -> 403; mismatched token role claim vs DB -> 401
    for token_key, expected_statuses in (
        ("hr_admin", (403,)),
        ("employee", (403,)),
        ("manager", (403,)),
        ("spoofed_sa", (401, 403)),
    ):
        headers = {"Authorization": f"Bearer {api_env['tokens'][token_key]}"}
        for method, url, payload in endpoints:
            r = await client.request(method, url, json=payload, headers=headers)
            assert r.status_code in expected_statuses, f"Unexpected {r.status_code} for {token_key} on {method} {url}"
            err = r.json()
            assert err["success"] is False
            assert err["code"] in ("FORBIDDEN", "UNAUTHORIZED")


@pytest.mark.asyncio
async def test_super_admin_feedback_list_approve_reject_404_and_leads(api_env, monkeypatch):
    client: httpx.AsyncClient = api_env["client"]
    SessionMaker = api_env["SessionMaker"]
    sa_headers = {"Authorization": f"Bearer {api_env['tokens']['super_admin']}"}
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/32")

    # Seed feedback via public endpoint + contacts via public endpoint
    f1_id = (
        await client.post(
            "/api/public/feedback",
            json=_valid_feedback(name="Alice One", email="alice@one.example.com", publish_consent=True),
            headers={"X-Forwarded-For": "198.51.100.1"},
        )
    ).json()["id"]
    f2_id = (
        await client.post(
            "/api/public/feedback",
            json=_valid_feedback(name="Bob Two", email="bob@two.example.com", publish_consent=True),
            headers={"X-Forwarded-For": "198.51.100.2"},
        )
    ).json()["id"]
    f3_id = (
        await client.post(
            "/api/public/feedback",
            json=_valid_feedback(name="Cara Three", email="cara@three.example.com", publish_consent=False),
            headers={"X-Forwarded-For": "198.51.100.3"},
        )
    ).json()["id"]

    # Empty query parameters (?status=&page=&limit=) work cleanly
    list_all = await client.get(
        "/api/v1/super-admin/feedback?status=&page=&limit=",
        headers=sa_headers,
    )
    assert list_all.status_code == 200
    body_all = list_all.json()
    assert body_all["total"] == 3
    assert body_all["page"] == 1
    assert body_all["limit"] == 50
    assert len(body_all["items"]) == 3
    assert set(body_all["items"][0].keys()) == {
        "id", "name", "email", "company", "rating", "message", "publish_consent", "status", "created_at",
    }
    # UTC ISO timestamp check
    parsed_dt = datetime.fromisoformat(body_all["items"][0]["created_at"])
    assert parsed_dt.utcoffset() == timedelta(0)

    # Limit > 200 -> 422
    over_limit = await client.get("/api/v1/super-admin/feedback?limit=201", headers=sa_headers)
    assert over_limit.status_code == 422
    assert over_limit.json()["code"] == "VALIDATION_ERROR"

    # Before moderation, consented f1 & f2 are visible publicly while private f3 stays hidden
    pre_mod_resp = await client.get("/api/public/testimonials")
    assert {it["id"] for it in pre_mod_resp.json()["items"]} == {f1_id, f2_id}

    # Approve f1
    approve_resp = await client.patch(
        f"/api/v1/super-admin/feedback/{f1_id}",
        json={"status": "approved"},
        headers=sa_headers,
    )
    assert approve_resp.status_code == 200
    approved = approve_resp.json()
    assert approved["id"] == f1_id
    assert approved["status"] == "approved"
    assert approved["reviewed_by"] == str(api_env["sa_user"].id)
    assert datetime.fromisoformat(approved["reviewed_at"]).utcoffset() == timedelta(0)

    # Approve f3 (no publish_consent -> still must NOT appear in public testimonials)
    approve_no_consent = await client.patch(
        f"/api/v1/super-admin/feedback/{f3_id}",
        json={"status": "approved"},
        headers=sa_headers,
    )
    assert approve_no_consent.status_code == 200

    # Reject f2
    reject_resp = await client.patch(
        f"/api/v1/super-admin/feedback/{f2_id}",
        json={"status": "rejected"},
        headers=sa_headers,
    )
    assert reject_resp.status_code == 200
    assert reject_resp.json()["status"] == "rejected"

    # Public testimonials now only exposes f1
    t_resp = await client.get("/api/public/testimonials")
    assert [it["id"] for it in t_resp.json()["items"]] == [f1_id]

    # Status filter & pagination on Super Admin GET /feedback
    approved_page = await client.get(
        "/api/v1/super-admin/feedback?status=approved&page=1&limit=1",
        headers=sa_headers,
    )
    assert approved_page.status_code == 200
    assert approved_page.json()["total"] == 2
    assert len(approved_page.json()["items"]) == 1

    rejected_list = await client.get(
        "/api/v1/super-admin/feedback?status=rejected",
        headers=sa_headers,
    )
    assert [it["id"] for it in rejected_list.json()["items"]] == [f2_id]

    # Seed one more unreviewed row and verify both ?status=new and ?status=pending return it
    f4_id = (
        await client.post(
            "/api/public/feedback",
            json=_valid_feedback(name="Dev Four", email="dev@four.example.com", publish_consent=True),
            headers={"X-Forwarded-For": "198.51.100.4"},
        )
    ).json()["id"]
    for alias in ("new", "pending", "PENDING"):
        alias_list = await client.get(
            f"/api/v1/super-admin/feedback?status={alias}",
            headers=sa_headers,
        )
        assert alias_list.status_code == 200
        assert [it["id"] for it in alias_list.json()["items"]] == [f4_id]

    # Newly consented unreviewed f4 also appears publicly alongside approved f1
    after_f4_resp = await client.get("/api/public/testimonials")
    assert {it["id"] for it in after_f4_resp.json()["items"]} == {f1_id, f4_id}

    invalid_filter = await client.get(
        "/api/v1/super-admin/feedback?status=invalid_state",
        headers=sa_headers,
    )
    assert invalid_filter.status_code == 422
    assert invalid_filter.json()["code"] == "VALIDATION_ERROR"

    # Invalid PATCH status -> 422
    bad_patch = await client.patch(
        f"/api/v1/super-admin/feedback/{f1_id}",
        json={"status": "new"},
        headers=sa_headers,
    )
    assert bad_patch.status_code == 422
    assert bad_patch.json()["code"] == "VALIDATION_ERROR"

    # 404 on missing feedback ID (valid UUID and non-UUID)
    for missing in (str(uuid.uuid4()), "not-a-valid-uuid"):
        miss_resp = await client.patch(
            f"/api/v1/super-admin/feedback/{missing}",
            json={"status": "approved"},
            headers=sa_headers,
        )
        assert miss_resp.status_code == 404
        assert miss_resp.json()["success"] is False
        assert miss_resp.json()["code"] == "NOT_FOUND"

    # Audit log entries were persisted
    async with SessionMaker() as s:
        audits = (
            await s.execute(
                select(AuditLog)
                .where(AuditLog.entity_type == "Feedback", AuditLog.entity_id.in_([f1_id, f2_id, f3_id]))
                .order_by(AuditLog.created_at.asc())
            )
        ).scalars().all()
        assert [a.action for a in audits] == [
            "SUPER_ADMIN_FEEDBACK_APPROVED",
            "SUPER_ADMIN_FEEDBACK_APPROVED",
            "SUPER_ADMIN_FEEDBACK_REJECTED",
        ]
        assert all(a.company_id is None for a in audits)

    # Leads endpoint: create two leads and verify newest-first ordering and exact fields
    lead1_id = (
        await client.post(
            "/api/public/contact",
            json=_valid_contact(
                name="First Lead",
                email="first@lead.example.com",
                company="FirstCo",
                team_size="10-20",
                message="First message",
            ),
            headers={"X-Forwarded-For": "198.51.100.11"},
        )
    ).json()["id"]
    await asyncio.sleep(0.02)
    lead2_id = (
        await client.post(
            "/api/public/contact",
            json=_valid_contact(
                name="Second Lead",
                email="second@lead.example.com",
                company="",
                team_size="",
                message="Second message",
            ),
            headers={"X-Forwarded-For": "198.51.100.12"},
        )
    ).json()["id"]

    leads_resp = await client.get("/api/v1/super-admin/leads", headers=sa_headers)
    assert leads_resp.status_code == 200
    leads_body = leads_resp.json()
    assert set(leads_body.keys()) == {"leads"}
    assert [l["id"] for l in leads_body["leads"]] == [lead2_id, lead1_id]
    newest, older = leads_body["leads"]
    assert set(newest.keys()) == {
        "id", "company_name", "contact_email", "name", "team_size", "message", "status", "created_at",
    }
    assert newest["company_name"] is None
    assert newest["contact_email"] == "second@lead.example.com"
    assert older["company_name"] == "FirstCo"
    assert older["contact_email"] == "first@lead.example.com"
    assert older["team_size"] == "10-20"
    assert datetime.fromisoformat(newest["created_at"]).utcoffset() == timedelta(0)


# ── 8. Alembic Single Head, Upgrade, Downgrade & Schema Drift ─────────────────


@pytest.mark.asyncio
async def test_alembic_single_head_upgrade_and_downgrade():
    cfg = Config("alembic.ini")
    script_dir = ScriptDirectory.from_config(cfg)
    heads = script_dir.get_heads()
    assert heads == ["20261216120000"]

    test_db_url = await _ensure_test_database_ready()
    env = dict(os.environ)
    env["DATABASE_URL"] = test_db_url
    env["POSTGRES_DB"] = TEST_DB_NAME

    # Downgrade our migration
    down = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "20261216100000"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert down.returncode == 0, f"Alembic downgrade failed:\n{down.stdout}\n{down.stderr}"

    engine = create_async_engine(test_db_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            fb_tbl = (await conn.execute(text("SELECT to_regclass('public.feedback')"))).scalar()
            cl_tbl = (await conn.execute(text("SELECT to_regclass('public.contact_leads')"))).scalar()
            assert fb_tbl is None
            assert cl_tbl is None
    finally:
        await engine.dispose()

    # Re-upgrade to head and verify tables, columns, and zero schema drift
    up = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert up.returncode == 0, f"Alembic upgrade failed:\n{up.stdout}\n{up.stderr}"

    engine = create_async_engine(test_db_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            fb_cols = {
                r[0]
                for r in (
                    await conn.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema = 'public' AND table_name = 'feedback'"
                        )
                    )
                ).fetchall()
            }
            cl_cols = {
                r[0]
                for r in (
                    await conn.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema = 'public' AND table_name = 'contact_leads'"
                        )
                    )
                ).fetchall()
            }
            assert fb_cols == {
                "id", "name", "email", "company", "rating", "message",
                "publish_consent", "source", "status", "created_at", "reviewed_at", "reviewed_by",
            }
            assert cl_cols == {
                "id", "name", "email", "company", "team_size", "message", "status", "created_at",
            }
            assert "company_id" not in fb_cols
            assert "company_id" not in cl_cols

        drift = await inspect_schema_drift(engine)
        assert drift["revision_match"] is True
        assert drift["missing_tables"] == 0
        assert drift["missing_columns"] == 0
        assert drift["schema_drift"] is False
    finally:
        await engine.dispose()
