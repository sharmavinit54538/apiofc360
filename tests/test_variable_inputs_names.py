"""Tests for created_by_name and approved_by_name enrichment on /api/v2/payroll/variable-inputs."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402


def _make_item(company_id: uuid.UUID, approver_id: uuid.UUID | None = None):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=uuid.uuid4(),
        employee_id=uuid.uuid4(),
        period_id=uuid.uuid4(),
        company_id=company_id,
        type="bonus",
        amount_paise=500000,
        units=None,
        rate_per_unit_paise=None,
        description="Q4 Performance Bonus",
        status="APPROVED" if approver_id else "PENDING",
        approved_by=approver_id,
        approved_at=now if approver_id else None,
        remarks="Approved",
        rejected_by=None,
        rejected_at=None,
        rejection_reason=None,
        created_at=now,
    )


def test_variable_inputs_list_detail_create_approve_include_user_names():
    company_id = uuid.uuid4()
    creator_id = uuid.uuid4()
    approver_id = uuid.uuid4()
    claims = {"sub": str(creator_id), "company_id": str(company_id), "role": "hr_admin"}
    item = _make_item(company_id, approver_id=approver_id)

    audit_res = MagicMock()
    audit_res.all.return_value = [(item.id, creator_id)]
    users_res = MagicMock()
    users_res.all.return_value = [
        (creator_id, "Vinit Sharma", "vinit@ofc360.com"),
        (approver_id, "QA Manager", "qa.manager@ofc360.com"),
    ]
    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(side_effect=[audit_res, users_res] * 4)

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: mock_db
    try:
        client = TestClient(app)

        with patch(
            "app.api.v2.payroll.variable_inputs.VariableInputService.list_inputs",
            new=AsyncMock(return_value={"items": [item], "total": 1, "page": 1, "limit": 20}),
        ):
            r_list = client.get("/api/v2/payroll/variable-inputs")
            assert r_list.status_code == 200, r_list.text
            row = r_list.json()["data"]["items"][0]
            assert row["created_by"] == str(creator_id)
            assert row["created_by_name"] == "Vinit Sharma"
            assert row["approved_by"] == str(approver_id)
            assert row["approved_by_name"] == "QA Manager"

        with patch(
            "app.api.v2.payroll.variable_inputs.VariableInputService.get_input",
            new=AsyncMock(return_value=item),
        ):
            r_det = client.get(f"/api/v2/payroll/variable-inputs/{item.id}")
            assert r_det.status_code == 200, r_det.text
            det = r_det.json()["data"]
            assert det["created_by_name"] == "Vinit Sharma"
            assert det["approved_by_name"] == "QA Manager"

        with patch(
            "app.api.v2.payroll.variable_inputs.VariableInputService.approve_input",
            new=AsyncMock(return_value=item),
        ):
            r_app = client.post(f"/api/v2/payroll/variable-inputs/{item.id}/approve", json={"remarks": "OK"})
            assert r_app.status_code == 200, r_app.text
            app_data = r_app.json()["data"]
            assert app_data["created_by_name"] == "Vinit Sharma"
            assert app_data["approved_by_name"] == "QA Manager"

        users_only_res = MagicMock()
        users_only_res.all.return_value = [
            (creator_id, "Vinit Sharma", "vinit@ofc360.com"),
            (approver_id, "QA Manager", "qa.manager@ofc360.com"),
        ]
        mock_db.execute = AsyncMock(return_value=users_only_res)
        with patch(
            "app.api.v2.payroll.variable_inputs.VariableInputService.create_input",
            new=AsyncMock(return_value=item),
        ):
            r_cr = client.post(
                "/api/v2/payroll/variable-inputs",
                json={
                    "employee_id": str(item.employee_id),
                    "period_id": str(item.period_id),
                    "type": "bonus",
                    "amount_paise": 500000,
                    "description": "Q4 Performance Bonus",
                },
            )
            assert r_cr.status_code == 201, r_cr.text
            cr_data = r_cr.json()["data"]
            assert cr_data["created_by"] == str(creator_id)
            assert cr_data["created_by_name"] == "Vinit Sharma"
    finally:
        app.dependency_overrides.clear()
