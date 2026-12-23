"""Tests for /api/v1/visitors, /api/v1/visitors/export, and /api/v1/offboarding RBAC."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.api.exits import get_exit_service  # noqa: E402
from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402
from app.schemas.exit import ExitListResponse  # noqa: E402


def test_visitors_and_offboarding_routes_registered():
    routes = {r.path for r in app.routes}
    assert "/api/v1/visitors" in routes
    assert "/api/v1/visitors/export" in routes
    assert "/api/v1/offboarding" in routes


def test_employee_gets_403_on_visitors_and_visitors_export():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    emp_user = SimpleNamespace(id=user_id, company_id=company_id, role="employee")
    emp = SimpleNamespace(id=uuid.uuid4(), role="employee")

    mock_db = AsyncMock()
    res_user = MagicMock()
    res_user.scalar_one_or_none.return_value = emp_user
    res_emp = MagicMock()
    res_emp.scalar_one_or_none.return_value = emp
    res_perm = MagicMock()
    res_perm.scalar_one_or_none.return_value = None
    mock_db.execute = AsyncMock(side_effect=[res_user, res_emp, res_perm, res_user, res_emp, res_perm])

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(user_id),
        "company_id": str(company_id),
        "role": "employee",
    }

    try:
        client = TestClient(app)
        resp_list = client.get("/api/v1/visitors")
        assert resp_list.status_code == 403, resp_list.text

        resp_exp = client.get("/api/v1/visitors/export")
        assert resp_exp.status_code == 403, resp_exp.text
    finally:
        app.dependency_overrides.clear()


def test_employee_gets_403_on_offboarding():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()

    app.dependency_overrides[get_db_session] = lambda: AsyncMock()
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(user_id),
        "company_id": str(company_id),
        "role": "employee",
    }

    try:
        client = TestClient(app)
        resp = client.get("/api/v1/offboarding")
        assert resp.status_code == 403, resp.text
    finally:
        app.dependency_overrides.clear()


def test_hr_admin_can_list_offboarding_and_export_visitors_csv():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    host_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    visitor = SimpleNamespace(
        id=uuid.uuid4(),
        name="Alice Guest",
        contact="9876543210",
        organization="Vendor Inc",
        purpose="Audit",
        host_employee_id=host_id,
        status="scheduled",
        scheduled_at=now,
        checked_in_at=None,
        checked_out_at=None,
    )
    host_emp = SimpleNamespace(id=host_id, first_name="Vinit", last_name="Sharma")

    mock_db = AsyncMock()
    res_visitors = MagicMock()
    res_visitors.scalars.return_value.all.return_value = [visitor]
    res_hosts = MagicMock()
    res_hosts.scalars.return_value.all.return_value = [host_emp]
    mock_db.execute = AsyncMock(side_effect=[res_visitors, res_hosts])

    mock_exit_svc = AsyncMock()
    mock_exit_svc.list_exits = AsyncMock(
        return_value=ExitListResponse(items=[], total=0, page=1, limit=20, pages=0)
    )

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_exit_service] = lambda: mock_exit_svc
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(user_id),
        "company_id": str(company_id),
        "role": "hr_admin",
    }

    try:
        with patch("app.api.v1.visitors._visitor_access", new=AsyncMock(return_value=None)):
            client = TestClient(app)

            exp_resp = client.get("/api/v1/visitors/export")
            assert exp_resp.status_code == 200, exp_resp.text
            assert "text/csv" in exp_resp.headers["content-type"]
            assert "Alice Guest" in exp_resp.text
            assert "Vinit Sharma" in exp_resp.text

            off_resp = client.get("/api/v1/offboarding")
            assert off_resp.status_code == 200, off_resp.text
    finally:
        app.dependency_overrides.clear()
