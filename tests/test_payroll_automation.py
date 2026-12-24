"""Tests for payroll automation settings, RBAC, logs, workflows, and snake/camel assign endpoint."""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402
from app.models.payroll import SalaryStructure  # noqa: E402
from app.models.payroll_models import Compensation  # noqa: E402
from app.services.payroll.automation_service import PayrollAutomationService  # noqa: E402


def _scalar(val):
    r = MagicMock()
    r.scalar_one_or_none.return_value = val
    r.scalar.return_value = val
    return r


def test_automation_endpoints_enforce_rbac_403_for_employee():
    claims = {"sub": str(uuid.uuid4()), "company_id": str(uuid.uuid4()), "role": "employee"}
    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: AsyncMock()
    try:
        client = TestClient(app)
        assert client.get("/api/v2/payroll/automation/settings").status_code == 403
        assert client.put("/api/v2/payroll/automation/settings", json={"auto_create_cycle": True}).status_code == 403
        assert client.get("/api/v2/payroll/automation/logs").status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_automation_settings_get_put_and_logs_for_hr_admin():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"}
    company = SimpleNamespace(id=company_id, hr_settings={})

    log_row = SimpleNamespace(
        id=uuid.uuid4(),
        action="SETTINGS_UPDATE",
        entity_id=None,
        new_status="SUCCESS",
        result="SUCCESS",
        reason="settings_update: 1 record(s) processed",
        extra_data={"records_processed": 1, "updated_keys": ["auto_create_cycle"]},
        created_at=datetime.now(timezone.utc),
    )

    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    mock_db.commit = AsyncMock()
    mock_db.execute = AsyncMock(return_value=_scalar(company))

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: mock_db
    try:
        client = TestClient(app)
        r_get = client.get("/api/v2/payroll/automation/settings")
        assert r_get.status_code == 200, r_get.text
        assert r_get.json()["data"]["auto_create_cycle"] is False
        assert r_get.json()["data"]["cutoff_day"] == 25

        r_put = client.put(
            "/api/v2/payroll/automation/settings",
            json={"auto_create_cycle": True, "cycle_start_day": 1, "cutoff_day": 24, "pay_day": 28, "auto_run_draft": True},
        )
        assert r_put.status_code == 200, r_put.text
        assert r_put.json()["data"]["auto_create_cycle"] is True
        assert r_put.json()["data"]["cutoff_day"] == 24
        assert company.hr_settings["payroll_automation"]["auto_run_draft"] is True

        # Invalid day rejected with 422
        r_bad = client.put("/api/v2/payroll/automation/settings", json={"cutoff_day": 31})
        assert r_bad.status_code == 422

        # Logs endpoint paginated
        count_res = MagicMock()
        count_res.scalar.return_value = 1
        rows_res = MagicMock()
        rows_res.scalars.return_value.all.return_value = [log_row]
        mock_db.execute = AsyncMock(side_effect=[count_res, rows_res])
        r_logs = client.get("/api/v2/payroll/automation/logs?page=1&limit=10")
        assert r_logs.status_code == 200, r_logs.text
        assert r_logs.json()["data"]["total"] == 1
        assert r_logs.json()["data"]["items"][0]["job_name"] == "SETTINGS_UPDATE"
    finally:
        app.dependency_overrides.clear()


async def test_auto_create_cycle_idempotent_and_post_finalization_never_disburses():
    company_id = uuid.uuid4()
    company = SimpleNamespace(id=company_id, hr_settings={})

    # 1) Create new OPEN cycle when none exists
    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    mock_db.flush = AsyncMock()
    mock_db.commit = AsyncMock()
    mock_db.execute = AsyncMock(side_effect=[_scalar(None), _scalar(company)])
    res1 = await PayrollAutomationService.auto_create_monthly_cycle(mock_db, company_id, target_year=2027, target_month=1)
    assert res1["created"] is True
    assert res1["status"] == "OPEN"

    # 2) Skip when cycle already exists
    existing = SimpleNamespace(id=uuid.uuid4(), status="OPEN")
    mock_db.execute = AsyncMock(return_value=_scalar(existing))
    res2 = await PayrollAutomationService.auto_create_monthly_cycle(mock_db, company_id, target_year=2027, target_month=1)
    assert res2["created"] is False
    assert res2["cycle_id"] == str(existing.id)

    # 3) Post-finalization marks bank file READY and auto_disbursed=False
    mock_db.execute = AsyncMock(return_value=_scalar(company))
    pf = await PayrollAutomationService.run_post_finalization_jobs(mock_db, company_id, uuid.uuid4())
    assert pf["bank_payout_file_status"] == "READY"
    assert pf["auto_disbursed"] is False
    assert pf["payslip_pdf_generation"] is True
    assert pf["statutory_export_pack_ready"] is True


def test_employee_salary_structure_assign_accepts_snake_and_camel_case():
    company_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    claims = {"sub": str(uuid.uuid4()), "company_id": str(company_id), "role": "hr_admin"}

    def _result(scalar=None, scalars_list=None):
        r = MagicMock()
        r.scalar_one_or_none.return_value = scalar
        sc = MagicMock()
        sc.all.return_value = scalars_list if scalars_list is not None else []
        sc.first.return_value = scalars_list[0] if scalars_list else None
        r.scalars.return_value = sc
        return r

    added = []
    mock_db = AsyncMock()
    mock_db.add = MagicMock(side_effect=lambda o: added.append(o))
    mock_db.commit = AsyncMock()

    async def _fake_refresh(obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = datetime.now(timezone.utc)

    mock_db.refresh = AsyncMock(side_effect=_fake_refresh)
    mock_db.execute = AsyncMock(
        side_effect=[
            _result(scalar=emp_id),
            _result(scalars_list=[]),
            _result(scalars_list=[]),
            _result(scalar=emp_id),
            _result(scalars_list=[]),
            _result(scalars_list=[]),
        ]
    )

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: mock_db
    try:
        client = TestClient(app)
        r_snake = client.post(
            f"/api/v1/payroll/employees/{emp_id}/salary-structure/assign",
            json={"annual_ctc": 600000, "effective_from": "2026-12-01"},
        )
        assert r_snake.status_code == 201, r_snake.text
        assert r_snake.json()["data"]["basic_monthly"] == 25000.0
        assert r_snake.json()["data"]["hra_monthly"] == 10000.0
        assert r_snake.json()["data"]["special_allowance_monthly"] == 15000.0

        r_camel = client.post(
            f"/api/v1/payroll/employees/{emp_id}/salary-structure/assign",
            json={"annualCtc": 1200000, "effectiveFrom": "2027-01-01"},
        )
        assert r_camel.status_code == 201, r_camel.text
        assert r_camel.json()["data"]["basic_monthly"] == 50000.0
        assert r_camel.json()["data"]["ctc_annual_paise"] == 120000000
        assert sum(1 for o in added if isinstance(o, SalaryStructure)) == 2
        assert sum(1 for o in added if isinstance(o, Compensation)) == 2
    finally:
        app.dependency_overrides.clear()
