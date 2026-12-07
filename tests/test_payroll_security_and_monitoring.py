"""Production security hardening, JWT/disabled-user/revocation & Task 11 monitoring tests."""

from datetime import datetime, timedelta, timezone
import os
import time
import uuid

from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.v2.payroll import monitoring as monitoring_mod
from app.core.config import settings
from app.core.redis_client import redis_client
from app.core.security import create_access_token
from app.db import database as db_mod
from app.db.database import get_db_session
from app import main as main_mod
from app.main import create_app
from app.utils.jwt import create_refresh_token
from app.models.company import Company
from app.models.employee import Employee
from app.models.payroll import PayrollRun, StatutoryComplianceConfig
from app.models.payroll_models import PayrollPeriod
from app.models.user import User, UserAccountStatus, UserRole
from payroll_disposable_guard import require_disposable_postgres

TEST_DATABASE_URL = os.getenv("PAYROLL_POSTGRES_TEST_URL")


@pytest.mark.asyncio
async def test_monitoring_health_rbac_superadmin_block_and_disabled_user(monkeypatch):
    if not TEST_DATABASE_URL:
        pytest.skip("PAYROLL_POSTGRES_TEST_URL is required")
    url = require_disposable_postgres(TEST_DATABASE_URL, os.getenv("PAYROLL_TEST_DISPOSABLE"))
    engine = create_async_engine(url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_db():
        async with factory() as session:
            yield session

    monkeypatch.setattr(monitoring_mod, "engine", engine)
    monkeypatch.setattr(main_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "engine", engine)

    cid = uuid.uuid4()
    admin_id = uuid.uuid4()
    disabled_id = uuid.uuid4()
    sa_id = uuid.uuid4()
    other_cid = uuid.uuid4()

    async with factory() as db:
        assert await db.scalar(text("SELECT current_database()")) == url.database
        sa_existing = (await db.execute(select(User).where(User.email == "superadmin@ofc360.com"))).scalar_one_or_none()
        if sa_existing is not None:
            sa_id = sa_existing.id
        db.add_all([
            Company(id=cid, name=f"SecMon {cid.hex[:6]}"),
            Company(id=other_cid, name=f"SecOther {other_cid.hex[:6]}"),
            User(
                id=admin_id, company_id=cid, name="Sec Admin", email=f"sa_{admin_id.hex[:6]}@ex.com",
                phone=f"91{admin_id.int % 10**8:08d}", password_hash="x", role=UserRole.ORG_OWNER,
                account_status=UserAccountStatus.ACTIVE.value, is_active=True, is_verified=True,
            ),
            User(
                id=disabled_id, company_id=cid, name="Suspended Admin", email=f"dis_{disabled_id.hex[:6]}@ex.com",
                phone=f"92{disabled_id.int % 10**8:08d}", password_hash="x", role=UserRole.PAYROLL_ADMIN,
                account_status="SUSPENDED", is_active=False, is_verified=True,
            ),
        ])
        if sa_existing is None:
            db.add(User(
                id=sa_id, company_id=None, name="Platform Super", email="superadmin@ofc360.com",
                phone=f"93{sa_id.int % 10**8:08d}", password_hash="x", role=UserRole.SUPER_ADMIN,
                account_status=UserAccountStatus.ACTIVE.value, is_active=True, is_verified=True,
            ))
        await db.commit()

    app = create_app()
    app.dependency_overrides[get_db_session] = _override_db
    admin_tok = create_access_token(str(admin_id), claims={"company_id": str(cid), "role": "org_owner"})
    disabled_tok = create_access_token(str(disabled_id), claims={"company_id": str(cid), "role": "payroll_admin"})
    sa_tok = create_access_token(str(sa_id), claims={"role": "super_admin"})
    refresh_tok = create_refresh_token(str(admin_id))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Liveness returns 200
        r_live = await client.get("/health/live")
        assert r_live.status_code == 200 and r_live.json()["status"] == "alive"

        # 2. Readiness fails closed (503) when USE_CELERY=True and broker/redis are unreachable
        monkeypatch.setattr(settings, "USE_CELERY", True)
        r_ready_down = await client.get("/health/ready")
        assert r_ready_down.status_code == 503
        assert r_ready_down.json()["ready"] is False
        monkeypatch.setattr(settings, "USE_CELERY", False)

        # 3. Unauthenticated request rejected (401)
        assert (await client.get("/api/v2/payroll/monitoring/health")).status_code == 401

        # 4. Refresh token cannot be used as Bearer access token (401)
        assert (
            await client.get("/api/v2/payroll/monitoring/health", headers={"Authorization": f"Bearer {refresh_tok}"})
        ).status_code == 401

        # 5. Disabled / suspended user rejected (401/403)
        r_dis = await client.get("/api/v2/payroll/monitoring/health", headers={"Authorization": f"Bearer {disabled_tok}"})
        assert r_dis.status_code in (401, 403)

        # 6. Super Admin strictly forbidden from tenant payroll monitoring (403)
        r_sa = await client.get("/api/v2/payroll/monitoring/health", headers={"Authorization": f"Bearer {sa_tok}"})
        assert r_sa.status_code == 403

        # 7. Active tenant admin retrieves sanitized monitoring health (no secrets/PII)
        r_ok = await client.get("/api/v2/payroll/monitoring/health", headers={"Authorization": f"Bearer {admin_tok}"})
        assert r_ok.status_code == 200
        body = r_ok.json()["data"]
        assert body["dependencies"]["database"] is True
        assert body["dependencies"]["schema"] is True
        assert body["dependencies"]["schema_drift"] is False
        assert any(a["code"] == "CA_COMPLIANCE_GATE_OPEN" for a in body["alerts"])
        assert "password" not in str(body).lower()

        # 8. Revoked / blacklisted token rejected (401)
        await redis_client.blacklist_token(admin_tok, ttl_seconds=60)
        r_revoked = await client.get("/api/v2/payroll/monitoring/health", headers={"Authorization": f"Bearer {admin_tok}"})
        assert r_revoked.status_code == 401

    app.dependency_overrides.clear()
    await engine.dispose()
