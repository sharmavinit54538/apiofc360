"""Tests for /api/v1/attendance/rosters and /api/v2/shifts/plans schemas and endpoints."""

from __future__ import annotations

import os
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.attendance.routers.rosters import require_entry_write, require_plan_create, require_plan_read  # noqa: E402
from app.attendance.schemas.shift import RosterEntryCreate, RosterPlanCreateRequest  # noqa: E402
from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402


def test_roster_and_shift_plan_routes_registered():
    routes = {r.path for r in app.routes}
    assert "/api/v1/attendance/rosters" in routes
    assert "/api/v1/attendance/rosters/plans" in routes
    assert "/api/v2/shifts/plans" in routes
    assert "/api/v2/shifts/plans/{plan_id}" in routes
    assert "/api/v2/shifts/plans/{plan_id}/publish" in routes
    assert "/api/v2/shifts/plans/{plan_id}/archive" in routes


def test_roster_entry_create_schema_accepts_frontend_aliases():
    emp_id = uuid.uuid4()
    shift_id = uuid.uuid4()
    model = RosterEntryCreate(
        employee_id=emp_id,
        shift_id=shift_id,
        date="2026-12-24",
        start_time="09:00",
        end_time="18:00",
        break_minutes=45,
        location="Hyderabad HQ",
        notes="Regular shift",
    )
    assert model.shift_date == date(2026, 12, 24)
    assert model.break_duration_minutes == 45
    assert model.work_location == "Hyderabad HQ"
    assert model.notes == "Regular shift"


def test_post_attendance_rosters_succeeds_for_hr_admin_and_manager():
    company_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    shift_id = uuid.uuid4()

    for role in ("hr_admin", "manager"):
        user_id = uuid.uuid4()
        claims = {"sub": str(user_id), "company_id": str(company_id), "role": role}
        app.dependency_overrides[get_db_session] = lambda: AsyncMock()
        app.dependency_overrides[require_entry_write] = lambda c=claims: c

        try:
            with (
                patch("app.attendance.routers.rosters._enforce_manager_scope_for_entry", new=AsyncMock()),
                patch("app.attendance.routers.rosters.RosterService") as mock_svc_cls,
            ):
                mock_svc_cls.return_value.create_entry = AsyncMock(
                    return_value={"id": str(uuid.uuid4()), "employee_id": str(emp_id), "status": "PENDING"}
                )
                client = TestClient(app)
                resp = client.post(
                    "/api/v1/attendance/rosters",
                    json={
                        "employee_id": str(emp_id),
                        "shift_id": str(shift_id),
                        "date": "2026-12-24",
                        "start_time": "09:00",
                        "end_time": "18:00",
                        "break_minutes": 60,
                        "location": "Hyderabad HQ",
                        "notes": "Assigned shift",
                    },
                )
            assert resp.status_code == 201, f"role={role} failed: {resp.text}"
            assert resp.json()["data"]["employee_id"] == str(emp_id)
        finally:
            app.dependency_overrides.clear()


def test_post_v2_shifts_plans_accepts_employee_ids_and_department_scope():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    plan_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"}

    req = RosterPlanCreateRequest(
        name="QA Dec Plan",
        department="QA",
        period_start="2026-12-21",
        period_end="2026-12-27",
        employee_ids=[emp_id],
    )
    assert req.employee_ids == [emp_id]

    app.dependency_overrides[get_db_session] = lambda: AsyncMock()
    app.dependency_overrides[require_plan_create] = lambda: claims

    try:
        with patch("app.attendance.routers.rosters.RosterService") as mock_svc_cls:
            mock_svc_cls.return_value.create_plan = AsyncMock(return_value=SimpleNamespace(id=plan_id))
            mock_svc_cls.return_value.get_plan = AsyncMock(
                return_value={"id": str(plan_id), "department": "QA", "status": "DRAFT"}
            )
            client = TestClient(app)

            resp = client.post(
                "/api/v2/shifts/plans",
                json={
                    "name": "QA Dec Plan",
                    "department": "QA",
                    "period_start": "2026-12-21",
                    "period_end": "2026-12-27",
                    "employee_ids": [str(emp_id)],
                },
            )
            assert resp.status_code == 201, resp.text
            assert resp.json()["data"]["status"] == "DRAFT"

            resp_dept = client.post(
                "/api/v2/shifts/plans",
                json={
                    "department": "Engineering",
                    "period_start": "2026-12-21",
                    "period_end": "2026-12-27",
                },
            )
            assert resp_dept.status_code == 201, resp_dept.text
    finally:
        app.dependency_overrides.clear()


def test_get_attendance_rosters_includes_draft_pending_and_accepts_date_from_to():
    from zoneinfo import ZoneInfo

    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"}

    app.dependency_overrides[get_db_session] = lambda: AsyncMock()
    app.dependency_overrides[require_plan_read] = lambda: claims

    try:
        with (
            patch("app.attendance.routers.rosters.get_company_tz", new=AsyncMock(return_value=ZoneInfo("Asia/Kolkata"))),
            patch("app.attendance.routers.rosters.RosterService") as mock_svc_cls,
        ):
            mock_svc_cls.return_value.list_entries = AsyncMock(
                return_value=(
                    [{"id": str(uuid.uuid4()), "plan_status": "DRAFT", "approval_status": "PENDING"}],
                    1,
                )
            )
            client = TestClient(app)
            resp = client.get("/api/v1/attendance/rosters?date_from=2026-12-21&date_to=2026-12-27")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["total"] == 1
        assert data["items"][0]["plan_status"] == "DRAFT"
        assert data["items"][0]["approval_status"] == "PENDING"
        kwargs = mock_svc_cls.return_value.list_entries.call_args.kwargs
        assert kwargs["include_drafts"] is True
        assert kwargs["date_from"] == date(2026, 12, 21)
        assert kwargs["date_to"] == date(2026, 12, 27)
    finally:
        app.dependency_overrides.clear()
