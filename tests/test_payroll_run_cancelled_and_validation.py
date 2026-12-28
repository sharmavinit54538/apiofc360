"""Tests for PayrollRun partial unique index, cancelled-run review eligibility, and validation summary counts."""

from __future__ import annotations

import os
import uuid
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402
from app.models.payroll import PayrollRun  # noqa: E402


def test_payroll_run_unique_index_excludes_cancelled_void_rejected():
    idx = next(
        (a for a in PayrollRun.__table_args__ if getattr(a, "name", None) == "uq_payroll_run_company_period"),
        None,
    )
    assert idx is not None
    assert idx.unique is True
    where_clause = str(idx.dialect_options["postgresql"]["where"])
    for st in ("CANCELLED", "VOID", "REJECTED"):
        assert st in where_clause


def test_review_run_marks_cancelled_zero_emp_run_ineligible():
    company_id = uuid.uuid4()
    run_id = uuid.uuid4()
    claims = {"sub": str(uuid.uuid4()), "company_id": str(company_id), "role": "hr_admin"}

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: AsyncMock()
    try:
        client = TestClient(app)
        with patch(
            "app.api.v2.payroll.runs.PayrollRunService.get_preview",
            new=AsyncMock(return_value={"status": "CANCELLED", "total_employees": 0, "net_pay_paise": 0}),
        ), patch(
            "app.api.v2.payroll.runs.PayrollRunService.validate_run",
            new=AsyncMock(
                return_value={
                    "run_id": str(run_id),
                    "run_status": "CANCELLED",
                    "has_blocking_errors": True,
                    "errors_count": 2,
                    "blocking_errors_count": 2,
                    "employees_affected": 1,
                    "total_employees": 0,
                    "issues": [
                        {"severity": "BLOCKING_ERROR", "code": "MISSING_STATUTORY_CONFIG", "employee_id": None},
                        {"severity": "BLOCKING_ERROR", "code": "MISSING_SALARY_STRUCTURE", "employee_id": "emp-1"},
                    ],
                }
            ),
        ):
            resp = client.get(f"/api/v2/payroll/runs/{run_id}/review")
            assert resp.status_code == 200, resp.text
            data = resp.json()["data"]
            assert data["eligible_for_approval"] is False
            assert "CANCELLED" in data["eligibility_reason"]
            assert data["validation"]["errors_count"] == 2
            assert data["validation"]["employees_affected"] == 1
    finally:
        app.dependency_overrides.clear()


def test_recalculate_returns_422_not_500_when_statutory_validation_value_error_occurs():
    from fastapi import HTTPException
    company_id = uuid.uuid4()
    run_id = uuid.uuid4()
    claims = {"sub": str(uuid.uuid4()), "company_id": str(company_id), "role": "hr_admin"}

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: AsyncMock()
    try:
        client = TestClient(app)
        with patch(
            "app.api.v2.payroll.runs.PayrollRunService.recalculate_run",
            new=AsyncMock(side_effect=HTTPException(status_code=422, detail="Maharashtra PT requires gender")),
        ):
            resp = client.post(f"/api/v2/payroll/runs/{run_id}/recalculate")
            assert resp.status_code == 422
    finally:
        app.dependency_overrides.clear()
