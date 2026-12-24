"""Tests for GET /api/v2/performance/cycles, cycles in GET /api/v2/performance, and POST /api/v2/performance/reviews."""

from __future__ import annotations

import os
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402


def _scalar_result(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _scalars_result(values):
    res = MagicMock()
    scalars = MagicMock()
    scalars.all.return_value = values
    res.scalars.return_value = scalars
    return res


def test_list_cycles_seeds_default_active_cycle_when_none_exist():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"}

    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(return_value=_scalars_result([]))
    mock_db.add = MagicMock()
    mock_db.commit = AsyncMock()
    mock_db.refresh = AsyncMock()

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: mock_db
    try:
        client = TestClient(app)
        resp = client.get("/api/v2/performance/cycles")
        assert resp.status_code == 200, resp.text
        cycles = resp.json()["data"]
        assert len(cycles) == 1
        assert cycles[0]["status"] == "ACTIVE"
        assert "Annual Review" in cycles[0]["name"]
        assert cycles[0]["id"] == cycles[0]["cycle_id"]
        mock_db.add.assert_called_once()
        mock_db.commit.assert_awaited_once()
    finally:
        app.dependency_overrides.clear()


def test_get_performance_includes_cycles_and_post_review_accepts_cycle_id():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    cycle_id = uuid.uuid4()
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"}

    cycle = SimpleNamespace(
        id=cycle_id,
        name="2026 Annual Review",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        status="ACTIVE",
    )
    employee = SimpleNamespace(id=emp_id, company_id=company_id, is_deleted=False)

    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    mock_db.commit = AsyncMock()

    # 1) GET /api/v2/performance: reviews, goals, cycles
    mock_db.execute = AsyncMock(
        side_effect=[_scalars_result([]), _scalars_result([]), _scalars_result([cycle])]
    )
    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: mock_db
    try:
        client = TestClient(app)
        r_perf = client.get("/api/v2/performance")
        assert r_perf.status_code == 200, r_perf.text
        data = r_perf.json()["data"]
        assert len(data["cycles"]) == 1
        assert data["cycles"][0]["cycle_id"] == str(cycle_id)

        # 2) POST /api/v2/performance/reviews accepts cycle_id -> 201 Created
        mock_db.execute = AsyncMock(
            side_effect=[
                _scalar_result(employee),  # validate_manager_access lookup
                _scalar_result(cycle),     # cycle lookup
                _scalar_result(employee),  # employee lookup
                _scalar_result(None),      # duplicate review check
            ]
        )
        r_rev = client.post(
            "/api/v2/performance/reviews",
            json={
                "employee_id": str(emp_id),
                "cycle_id": str(cycle_id),
                "self_rating": 4,
                "reviewer_rating": 4,
            },
        )
        assert r_rev.status_code == 201, r_rev.text
        assert r_rev.json()["data"]["employeeId"] == str(emp_id)
    finally:
        app.dependency_overrides.clear()
