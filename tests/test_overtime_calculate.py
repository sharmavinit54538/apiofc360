"""Tests for POST /api/v1/payroll/overtime/calculate Compensation fallback, period_id, and explicit rate."""

from __future__ import annotations

import os
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402


def test_overtime_calculate_falls_back_to_compensation_and_supports_explicit_rate():
    company_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    period_id = uuid.uuid4()
    claims = {"sub": str(uuid.uuid4()), "company_id": str(company_id), "role": "hr_admin"}

    period = SimpleNamespace(id=period_id, company_id=company_id, period_month=12, period_year=2026)
    setting = SimpleNamespace(
        standard_multiplier=Decimal("1.5"),
        weekend_multiplier=Decimal("2.0"),
        holiday_multiplier=Decimal("2.0"),
        night_shift_multiplier=Decimal("1.75"),
        emergency_multiplier=Decimal("2.5"),
    )

    period_res = MagicMock()
    period_res.scalar_one_or_none.return_value = period
    sal_none_res = MagicMock()
    sal_none_res.scalar_one_or_none.return_value = None
    comp_row_res = MagicMock()
    comp_row_res.first.return_value = (4000000, 96000000)  # ₹40,000 basic/month

    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(side_effect=[period_res, sal_none_res, comp_row_res])

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: mock_db
    try:
        client = TestClient(app)

        # 1) Compensation fallback with period_id (no SalaryStructure row)
        with patch(
            "app.services.overtime_setting_service.OvertimeSettingService.get_settings",
            new=AsyncMock(return_value=setting),
        ), patch(
            "app.services.overtime_setting_service.OvertimeSettingService.resolve_company_schedule_basis",
            new=AsyncMock(return_value=(25, Decimal("8.00"), "roster_policy")),
        ):
            resp = client.post(
                "/api/v1/payroll/overtime/calculate",
                json={
                    "employee_id": str(emp_id),
                    "period_id": str(period_id),
                    "overtime_hours": 4,
                    "ot_type": "STANDARD",
                },
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["basic_salary"] == 40000.0
        assert data["hourly_rate"] == 200.0
        assert data["multiplier"] == 1.5
        assert data["total_overtime_pay"] == 1200.0

        # 2) Explicit units * rate_per_unit fast-path
        resp2 = client.post(
            "/api/v1/payroll/overtime/calculate",
            json={
                "employee_id": str(emp_id),
                "units": 3,
                "rate_per_unit": 250,
            },
        )
        assert resp2.status_code == 200, resp2.text
        d2 = resp2.json()["data"]
        assert d2["basis_source"] == "explicit_rate"
        assert d2["total_overtime_pay"] == 750.0
        assert d2["amount_paise"] == 75000
    finally:
        app.dependency_overrides.clear()
