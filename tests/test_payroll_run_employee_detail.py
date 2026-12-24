"""Tests for GET /api/v2/payroll/runs/{runId}/employees/{employeeId} lookup by employee_id and row id."""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402


def test_get_run_employee_matches_employee_id_and_row_id():
    company_id = uuid.uuid4()
    run_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    row_id = uuid.uuid4()
    claims = {"sub": str(uuid.uuid4()), "company_id": str(company_id), "role": "hr_admin"}

    run_obj = SimpleNamespace(id=run_id, company_id=company_id, status="CALCULATED")
    run_emp = SimpleNamespace(
        id=row_id,
        run_id=run_id,
        employee_id=emp_id,
        gross_pay_paise=8000000,
        net_pay_paise=7200000,
        validation_status="VALID",
    )

    res = MagicMock()
    res.scalars.return_value.first.return_value = run_emp
    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(return_value=res)

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: mock_db
    try:
        client = TestClient(app)
        with patch(
            "app.services.payroll.run_service.PayrollRunService.get_run",
            new=AsyncMock(return_value=run_obj),
        ):
            r1 = client.get(f"/api/v2/payroll/runs/{run_id}/employees/{emp_id}")
            assert r1.status_code == 200, r1.text
            assert r1.json()["data"]["employee_id"] == str(emp_id)

            r2 = client.get(f"/api/v2/payroll/runs/{run_id}/employees/{row_id}")
            assert r2.status_code == 200, r2.text
            assert r2.json()["data"]["id"] == str(row_id)
    finally:
        app.dependency_overrides.clear()
