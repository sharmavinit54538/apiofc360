"""Tests for employee_count in GET /api/v2/payroll/cycles."""

from __future__ import annotations

import os
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402


def _period(month: int, year: int, company_id: uuid.UUID):
    return SimpleNamespace(
        id=uuid.uuid4(),
        company_id=company_id,
        name=f"Period {month}/{year}",
        period_month=month,
        period_year=year,
        status="OPEN",
        start_date=date(year, month, 1),
        end_date=date(year, month, 28),
        processing_date=None,
        payment_date=None,
        pay_date=None,
        is_locked=False,
        remarks=None,
        created_at=None,
        updated_at=None,
    )


def test_list_cycles_includes_employee_count_from_run_or_active_employees():
    company_id = uuid.uuid4()
    claims = {"sub": str(uuid.uuid4()), "company_id": str(company_id), "role": "hr_admin"}
    p_with_run = _period(12, 2026, company_id)
    p_without_run = _period(11, 2026, company_id)

    run_res = MagicMock()
    run_res.all.return_value = [(p_with_run.id, 6)]
    emp_count_res = MagicMock()
    emp_count_res.scalar.return_value = 5

    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(side_effect=[run_res, emp_count_res])

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: mock_db
    try:
        client = TestClient(app)
        with patch(
            "app.api.v2.payroll.cycles.PayrollCycleService.list_cycles",
            new=AsyncMock(return_value={"items": [p_with_run, p_without_run], "total": 2, "page": 1, "page_size": 50}),
        ):
            resp = client.get("/api/v2/payroll/cycles")
            assert resp.status_code == 200, resp.text
            items = {i["id"]: i for i in resp.json()["data"]["items"]}
            assert items[str(p_with_run.id)]["employee_count"] == 6
            assert items[str(p_without_run.id)]["employee_count"] == 5
    finally:
        app.dependency_overrides.clear()
