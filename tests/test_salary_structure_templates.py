"""Tests for reusable company-wide salary structure templates on POST/GET /api/v1/payroll/salary-structures."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402


def test_create_reusable_salary_structure_template_without_employee_id():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"}

    saved = []
    mock_db = AsyncMock()
    mock_db.add = MagicMock(side_effect=lambda obj: saved.append(obj))
    mock_db.commit = AsyncMock()

    async def _fake_refresh(obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = datetime.now(timezone.utc)
        if getattr(obj, "is_active", None) is None:
            obj.is_active = True

    mock_db.refresh = AsyncMock(side_effect=_fake_refresh)

    list_res = MagicMock()
    scalars = MagicMock()
    scalars.all.side_effect = lambda: saved
    list_res.scalars.return_value = scalars
    mock_db.execute = AsyncMock(return_value=list_res)

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: mock_db
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/v1/payroll/salary-structures",
            json={
                "code": "STD_MONTHLY",
                "name": "Standard Monthly Structure",
                "components": ["BASIC", "HRA", "SPECIAL_ALLOWANCE"],
            },
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()["data"]
        assert data["employee_id"] is None
        assert data["is_template"] is True
        assert data["code"] == "STD_MONTHLY"
        assert data["name"] == "Standard Monthly Structure"
        assert data["components"] == ["BASIC", "HRA", "SPECIAL_ALLOWANCE"]

        # GET /api/v1/payroll/salary-structures returns the template for dropdown population
        r_list = client.get("/api/v1/payroll/salary-structures")
        assert r_list.status_code == 200, r_list.text
        items = r_list.json()["data"]["items"]
        assert len(items) == 1
        assert items[0]["code"] == "STD_MONTHLY"
        assert items[0]["is_template"] is True
    finally:
        app.dependency_overrides.clear()
