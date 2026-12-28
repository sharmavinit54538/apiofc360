"""Tests for payroll audit consistency: compensation structure/KPI sync and approval_summary routing."""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402


def test_list_compensations_includes_structure_fields_and_consistent_summary():
    company_id = uuid.uuid4()
    emp_with = uuid.uuid4()
    emp_zero = uuid.uuid4()
    ss_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    claims = {"sub": str(uuid.uuid4()), "company_id": str(company_id), "role": "hr_admin"}

    comp_with = SimpleNamespace(
        id=uuid.uuid4(),
        employee_id=emp_with,
        company_id=company_id,
        ctc_annual_paise=60000000,
        basic_monthly_paise=2500000,
        hra_monthly_paise=1000000,
        special_allowance_monthly_paise=1500000,
        effective_date=date(2026, 12, 1),
        status="ACTIVE",
        remarks="STD_MONTHLY",
        created_at=now,
    )
    comp_zero = SimpleNamespace(
        id=uuid.uuid4(),
        employee_id=emp_zero,
        company_id=company_id,
        ctc_annual_paise=0,
        basic_monthly_paise=0,
        hra_monthly_paise=0,
        special_allowance_monthly_paise=0,
        effective_date=date(2026, 12, 1),
        status="ACTIVE",
        remarks=None,
        created_at=now,
    )
    ss_row = SimpleNamespace(
        id=ss_id,
        employee_id=emp_with,
        annual_ctc=Decimal("600000.00"),
        other_allowances={"_template_meta": {"is_template": True, "code": "STD_MONTHLY", "name": "Standard Monthly"}},
    )

    ss_res = MagicMock()
    ss_res.scalars.return_value.all.return_value = [ss_row]
    cnt_res = MagicMock()
    cnt_res.scalar.return_value = 6

    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(side_effect=[ss_res, cnt_res])

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: mock_db
    try:
        client = TestClient(app)
        with patch(
            "app.api.v2.payroll.compensation.CompensationService.list_compensations",
            new=AsyncMock(return_value={"items": [comp_with, comp_zero], "total": 2, "page": 1, "limit": 20}),
        ):
            resp = client.get("/api/v2/payroll/compensations")
            assert resp.status_code == 200, resp.text
            data = resp.json()["data"]
            by_emp = {i["employee_id"]: i for i in data["items"]}
            assert by_emp[str(emp_with)]["has_structure"] is True
            assert by_emp[str(emp_with)]["salary_structure_id"] == str(ss_id)
            assert by_emp[str(emp_with)]["salary_structure_name"] == "Standard Monthly"
            assert by_emp[str(emp_zero)]["has_structure"] is False
            assert by_emp[str(emp_zero)]["salary_structure_id"] is None

            summary = data["summary"]
            assert summary["total_active_employees"] == 6
            assert summary["with_structure"] == 1
            assert summary["without_structure"] == 5
    finally:
        app.dependency_overrides.clear()


def test_list_compensations_empty_state_has_zero_counts_not_null():
    company_id = uuid.uuid4()
    claims = {"sub": str(uuid.uuid4()), "company_id": str(company_id), "role": "hr_admin"}

    cnt_res = MagicMock()
    cnt_res.scalar.return_value = 6
    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(return_value=cnt_res)

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: mock_db
    try:
        client = TestClient(app)
        with patch(
            "app.api.v2.payroll.compensation.CompensationService.list_compensations",
            new=AsyncMock(return_value={"items": [], "total": 0, "page": 1, "limit": 20}),
        ):
            resp = client.get("/api/v2/payroll/compensations")
            assert resp.status_code == 200, resp.text
            data = resp.json()["data"]
            assert data["items"] == []
            assert data["total"] == 0
            assert data["summary"] == {
                "total_active_employees": 6,
                "with_structure": 0,
                "without_structure": 6,
            }
    finally:
        app.dependency_overrides.clear()
