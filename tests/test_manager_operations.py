"""Tests for Manager Shifts, Attendance, Regularization, and Calendar endpoints."""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.core.rbac import RoleEnum  # noqa: E402
from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402
from app.services.calendar_service import get_calendar_service  # noqa: E402


def test_manager_operation_routes_registered():
    routes = {r.path for r in app.routes}
    assert "/api/v1/manager/shifts/schedule" in routes
    assert "/api/v1/manager/shifts/change-requests" in routes
    assert "/api/v1/manager/shifts/change-requests/{request_id}/approve" in routes
    assert "/api/v1/manager/shifts/change-requests/{request_id}/reject" in routes
    assert "/api/v1/manager/attendance" in routes
    assert "/api/v1/manager/attendance/regularization" in routes
    assert "/api/v1/manager/attendance/regularization/{regularization_id}/review" in routes
    assert "/api/v1/manager/calendar" in routes


def test_manager_shifts_schedule_returns_team_schedule():
    company_id = uuid.uuid4()
    mgr_user_id = uuid.uuid4()
    emp = SimpleNamespace(
        id=uuid.uuid4(),
        employee_id="EMP101",
        first_name="Ananya",
        last_name="Rao",
        department="Engineering",
    )
    resolved_day = SimpleNamespace(
        business_date=date.today(),
        shift_id=uuid.uuid4(),
        shift_name="General Shift",
        start_dt=datetime.combine(date.today(), time(9, 0)),
        end_dt=datetime.combine(date.today(), time(18, 0)),
        is_off=False,
        is_holiday=False,
        scheduled_gross_hours=9.0,
    )

    mock_db = AsyncMock()
    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(mgr_user_id),
        "company_id": str(company_id),
        "role": RoleEnum.MANAGER.value,
    }

    try:
        with (
            patch("app.api.v1.manager.operations.get_company_tz", new=AsyncMock(return_value=ZoneInfo("Asia/Kolkata"))),
            patch("app.api.v1.manager.operations.get_employee_tz", new=AsyncMock(return_value=ZoneInfo("Asia/Kolkata"))),
            patch("app.api.v1.manager.operations._get_scoped_employees", new=AsyncMock(return_value=[emp])),
            patch("app.api.v1.manager.operations.ShiftService") as mock_shift_cls,
        ):
            mock_shift_cls.return_value.resolve_range = AsyncMock(return_value=[resolved_day])
            client = TestClient(app)
            resp = client.get("/api/v1/manager/shifts/schedule")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["total"] == 1
        assert data["items"][0]["employee_name"] == "Ananya Rao"
        assert data["items"][0]["shift_name"] == "General Shift"
        assert len(data["items"][0]["schedule"]) == 1
    finally:
        app.dependency_overrides.clear()


def test_manager_shift_change_requests_and_approve():
    company_id = uuid.uuid4()
    mgr_user_id = uuid.uuid4()
    req_id = uuid.uuid4()
    cur_shift_id = uuid.uuid4()
    req_shift_id = uuid.uuid4()
    req_obj = SimpleNamespace(
        id=req_id,
        employee_id=uuid.uuid4(),
        current_shift_id=cur_shift_id,
        requested_shift_id=req_shift_id,
        effective_date=date.today(),
        end_date=None,
        reason="Need evening shift",
        status="APPROVED",
        reviewed_by=mgr_user_id,
        reviewed_at=datetime.now(timezone.utc),
        review_note="OK",
    )

    mock_db = AsyncMock()
    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(mgr_user_id),
        "company_id": str(company_id),
        "role": RoleEnum.MANAGER.value,
    }

    try:
        with (
            patch("app.api.v1.manager.operations.ShiftManagementService") as mock_svc_cls,
            patch(
                "app.attendance.routers.shifts._load_shift_names_for_request",
                new=AsyncMock(return_value={cur_shift_id: "General Shift", req_shift_id: "QA Evening Shift"}),
            ),
        ):
            mock_svc_cls.return_value.list_change_requests = AsyncMock(
                return_value=([{"id": str(req_id), "status": "PENDING", "requested_shift_name": "QA Evening Shift"}], 1)
            )
            mock_svc_cls.return_value.approve_change_request = AsyncMock(return_value=req_obj)
            client = TestClient(app)

            list_resp = client.get("/api/v1/manager/shifts/change-requests")
            assert list_resp.status_code == 200, list_resp.text
            assert list_resp.json()["data"]["total"] == 1
            assert list_resp.json()["data"]["items"][0]["requested_shift_name"] == "QA Evening Shift"

            app_resp = client.post(f"/api/v1/manager/shifts/change-requests/{req_id}/approve", json={"note": "OK"})
            assert app_resp.status_code == 200, app_resp.text
            assert app_resp.json()["data"]["status"] == "APPROVED"
            assert app_resp.json()["data"]["requested_shift_name"] == "QA Evening Shift"
            assert app_resp.json()["data"]["current_shift_name"] == "General Shift"
    finally:
        app.dependency_overrides.clear()


async def test_create_shift_succeeds_without_name_error():
    from app.attendance.services.shift_management_service import ShiftManagementService

    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    mock_db.flush = AsyncMock()
    mock_db.commit = AsyncMock()
    mock_db.refresh = AsyncMock()

    svc = ShiftManagementService(mock_db)
    svc._resolve_or_validate_code = AsyncMock(return_value="QA_EVENING")
    svc._check_duplicate_shift = AsyncMock()
    svc._invalidate_cache_safe = AsyncMock()

    with (
        patch("app.attendance.services.shift_management_service.create_audit_entry", return_value=SimpleNamespace()),
        patch("app.attendance.services.shift_management_service.record_roster_audit"),
    ):
        shift = await svc.create_shift(
            company_id=company_id,
            created_by=user_id,
            name="QA Evening Shift",
            code="QA_EVENING",
            start_time="14:00",
            end_time="23:00",
        )
    assert shift.name == "QA Evening Shift"
    assert shift.code == "QA_EVENING"


def test_manager_attendance_and_regularization():
    company_id = uuid.uuid4()
    mgr_user_id = uuid.uuid4()
    team_emp_id = uuid.uuid4()

    mock_db = AsyncMock()
    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(mgr_user_id),
        "company_id": str(company_id),
        "role": RoleEnum.MANAGER.value,
    }

    try:
        with (
            patch("app.api.v1.manager.operations.AttendanceHistoryService") as mock_hist_cls,
            patch("app.api.v1.manager.operations._resolve_manager_team_ids", new=AsyncMock(return_value={team_emp_id})),
            patch("app.api.v1.manager.operations.AttendanceCoreService") as mock_core_cls,
        ):
            mock_hist_cls.return_value.get_team_attendance = AsyncMock(return_value=([], 0))
            mock_core_cls.return_value.list_regularizations = AsyncMock(
                return_value={"items": [{"id": str(uuid.uuid4()), "status": "PENDING"}], "total": 1, "page": 1, "limit": 20}
            )
            client = TestClient(app)

            att_resp = client.get("/api/v1/manager/attendance")
            assert att_resp.status_code == 200, att_resp.text
            assert att_resp.json()["data"]["total"] == 0

            reg_resp = client.get("/api/v1/manager/attendance/regularization")
            assert reg_resp.status_code == 200, reg_resp.text
            assert reg_resp.json()["data"]["total"] == 1
    finally:
        app.dependency_overrides.clear()


def test_manager_calendar_returns_events_holidays_and_team_leaves():
    company_id = uuid.uuid4()
    mgr_user_id = uuid.uuid4()
    team_emp = SimpleNamespace(id=uuid.uuid4(), first_name="Kabir", last_name="Sen")
    leave = SimpleNamespace(
        id=uuid.uuid4(),
        employee_id=team_emp.id,
        employee=team_emp,
        leave_type="Casual Leave",
        start_date=date.today(),
        end_date=date.today(),
        total_days=Decimal("1.0"),
        status="APPROVED",
    )

    mock_db = AsyncMock()
    res_leaves = MagicMock()
    res_leaves.scalars.return_value.all.return_value = [leave]
    mock_db.execute = AsyncMock(return_value=res_leaves)

    mock_cal = AsyncMock()
    mock_cal.list_events = AsyncMock(return_value=[{"id": str(uuid.uuid4()), "title": "All Hands"}])
    mock_cal.list_holidays = AsyncMock(return_value=[{"id": str(uuid.uuid4()), "name": "Republic Day"}])

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(mgr_user_id),
        "company_id": str(company_id),
        "role": RoleEnum.MANAGER.value,
    }
    app.dependency_overrides[get_calendar_service] = lambda: mock_cal

    try:
        with (
            patch("app.api.v1.manager.operations.get_company_tz", new=AsyncMock(return_value=ZoneInfo("Asia/Kolkata"))),
            patch("app.api.v1.manager.operations._resolve_manager_team_ids", new=AsyncMock(return_value={team_emp.id})),
        ):
            client = TestClient(app)
            resp = client.get("/api/v1/manager/calendar")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert len(data["events"]) == 1
        assert len(data["holidays"]) == 1
        assert len(data["team_leaves"]) == 1
        assert data["team_leaves"][0]["employee_name"] == "Kabir Sen"
    finally:
        app.dependency_overrides.clear()


def test_manager_operations_reject_employee_role():
    company_id = uuid.uuid4()
    app.dependency_overrides[get_db_session] = lambda: AsyncMock()
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(uuid.uuid4()),
        "company_id": str(company_id),
        "role": RoleEnum.EMPLOYEE.value,
    }

    try:
        client = TestClient(app)
        for path in (
            "/api/v1/manager/shifts/schedule",
            "/api/v1/manager/shifts/change-requests",
            "/api/v1/manager/attendance",
            "/api/v1/manager/attendance/regularization",
            "/api/v1/manager/calendar",
        ):
            resp = client.get(path)
            assert resp.status_code == 403, f"{path} returned {resp.status_code}"
    finally:
        app.dependency_overrides.clear()
