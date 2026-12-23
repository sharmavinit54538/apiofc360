"""Tests for Manager Leaves Calendar (start_date/end_date) and reviewed_by/reviewed_at on GET /api/v1/leaves/requests."""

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

from app.core.rbac import RoleEnum  # noqa: E402
from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402
from app.repositories.leave_repository import LeaveRepository  # noqa: E402
from app.schemas.leave import LeaveRequestDetailResponse  # noqa: E402


def test_manager_leaves_calendar_accepts_start_end_dates_and_defaults():
    company_id = uuid.uuid4()
    mgr_user_id = uuid.uuid4()
    mgr_emp_id = uuid.uuid4()

    mock_db = AsyncMock()
    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(mgr_user_id),
        "company_id": str(company_id),
        "role": RoleEnum.MANAGER.value,
    }

    try:
        with (
            patch("app.api.v1.manager.leaves._get_manager_team_scope", new=AsyncMock(return_value={mgr_emp_id})),
            patch("app.api.v1.manager.leaves.LeaveService") as mock_svc_cls,
        ):
            mock_svc_cls.return_value.get_all_leave_requests = AsyncMock(return_value=([], 0))
            client = TestClient(app)

            # 1. With start_date & end_date (previously 422)
            resp = client.get("/api/v1/manager/leaves/calendar?start_date=2026-12-01&end_date=2026-12-31")
            assert resp.status_code == 200, resp.text
            call_kwargs = mock_svc_cls.return_value.get_all_leave_requests.call_args.kwargs
            assert call_kwargs["from_date"] == date(2026, 12, 1)
            assert call_kwargs["to_date"] == date(2026, 12, 31)
            assert call_kwargs["team_employee_ids"] == {mgr_emp_id}

            # 2. Without any date params (defaults to current month)
            resp_default = client.get("/api/v1/manager/leaves/calendar")
            assert resp_default.status_code == 200, resp_default.text
    finally:
        app.dependency_overrides.clear()


def test_leaves_requests_returns_reviewed_by_and_reviewed_at():
    company_id = uuid.uuid4()
    hr_user_id = uuid.uuid4()
    reviewer_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    row = SimpleNamespace(
        id=uuid.uuid4(),
        employee_id=uuid.uuid4(),
        first_name="Aarav",
        last_name="Patel",
        employee_code="EMP100",
        employee_designation="Engineer",
        profile_photo_url=None,
        dept_rel_name="Engineering",
        emp_department="Engineering",
        applicant_role="employee",
        employee_role="employee",
        assigned_approver_id=None,
        assigned_exec_first_name=None,
        assigned_exec_last_name=None,
        assigned_exec_designation=None,
        assigned_exec_department=None,
        rep_mgr_id=None,
        rep_mgr_first_name=None,
        rep_mgr_last_name=None,
        rep_mgr_designation=None,
        rep_mgr_department=None,
        leave_type="Casual Leave",
        start_date=date(2026, 12, 24),
        end_date=date(2026, 12, 25),
        total_days=Decimal("2.0"),
        reason="Personal work",
        status="APPROVED",
        approved_by_id=reviewer_id,
        rejection_reason=None,
        reviewed_by_id=reviewer_id,
        reviewed_by_name="Priya Manager",
        reviewed_by_role="manager",
        reviewed_at=now,
        created_at=now,
        updated_at=now,
        duration_type="FULL_DAY",
        half_day_dates=None,
    )

    dto = LeaveRepository._row_to_leave_detail_dto(row)
    assert dto.reviewed_by == "Priya Manager"


def test_manager_leaves_requests_and_history_use_team_scope():
    company_id = uuid.uuid4()
    mgr_user_id = uuid.uuid4()
    ruble_emp_id = uuid.uuid4()

    mock_db = AsyncMock()
    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(mgr_user_id),
        "company_id": str(company_id),
        "role": RoleEnum.MANAGER.value,
    }

    try:
        with (
            patch("app.api.v1.manager.leaves._get_manager_team_scope", new=AsyncMock(return_value={ruble_emp_id})),
            patch("app.api.v1.manager.leaves.LeaveService") as mock_svc_cls,
        ):
            mock_svc_cls.return_value.get_all_leave_requests = AsyncMock(return_value=([], 0))
            client = TestClient(app)

            req_resp = client.get("/api/v1/manager/leaves/requests")
            assert req_resp.status_code == 200, req_resp.text
            assert mock_svc_cls.return_value.get_all_leave_requests.call_args.kwargs["team_employee_ids"] == {ruble_emp_id}

            hist_resp = client.get("/api/v1/manager/leaves/history")
            assert hist_resp.status_code == 200, hist_resp.text
            assert mock_svc_cls.return_value.get_all_leave_requests.call_args.kwargs["team_employee_ids"] == {ruble_emp_id}
    finally:
        app.dependency_overrides.clear()


def test_managers_team_endpoint_returns_reporting_team_with_limit():
    company_id = uuid.uuid4()
    mgr_user_id = uuid.uuid4()
    ruble_emp = SimpleNamespace(
        id=uuid.uuid4(),
        employee_id="EMP500",
        first_name="Ruble",
        last_name="Thakur",
        company_email="ruble@ofc360.com",
        personal_email="ruble@gmail.com",
        department="QA",
        designation="QA Engineer",
        status="ACTIVE",
    )

    mock_db = AsyncMock()
    res_emps = MagicMock()
    res_emps.scalars.return_value.all.return_value = [ruble_emp]
    mock_db.execute = AsyncMock(return_value=res_emps)

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(mgr_user_id),
        "company_id": str(company_id),
        "role": RoleEnum.MANAGER.value,
    }

    try:
        with patch(
            "app.api.v1.manager.approvals._resolve_manager_team_ids",
            new=AsyncMock(return_value={ruble_emp.id}),
        ):
            client = TestClient(app)
            resp = client.get("/api/v1/managers/team?limit=500")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert len(data) == 1
        assert data[0]["name"] == "Ruble Thakur"
        assert data[0]["id"] == str(ruble_emp.id)
    finally:
        app.dependency_overrides.clear()
    assert dto.reviewed_by_name == "Priya Manager"
    assert dto.reviewed_at == now

    mock_db = AsyncMock()
    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(hr_user_id),
        "company_id": str(company_id),
        "role": RoleEnum.HR_ADMIN.value,
    }

    try:
        with patch("app.api.leaves.LeaveService") as mock_svc_cls:
            mock_svc_cls.return_value.get_all_leave_requests = AsyncMock(return_value=([dto], 1))
            mock_svc_cls.return_value.repo.serialize_leave_detail.side_effect = lambda item, **kwargs: item
            client = TestClient(app)
            resp = client.get("/api/v1/leaves/requests")
        assert resp.status_code == 200, resp.text
        item = resp.json()["data"][0]
        assert item["reviewed_by"] == "Priya Manager"
        assert item["reviewed_by_name"] == "Priya Manager"
        assert item["reviewed_at"] is not None
    finally:
        app.dependency_overrides.clear()


def test_leave_detail_response_coerces_user_orm_reviewed_by():
    now = datetime.now(timezone.utc)
    dto = LeaveRequestDetailResponse.model_validate(
        SimpleNamespace(
            id=uuid.uuid4(),
            employee_id=uuid.uuid4(),
            employee_name="Aarav Patel",
            leave_type="Sick Leave",
            start_date=date(2026, 12, 24),
            end_date=date(2026, 12, 24),
            total_days=Decimal("1.0"),
            reason="Fever and rest",
            status="APPROVED",
            reviewed_by=SimpleNamespace(name="Priya Manager", role="manager"),
            reviewed_by_name="Priya Manager",
            reviewed_at=now,
            created_at=now,
            updated_at=now,
        )
    )
    assert dto.reviewed_by == "Priya Manager"


def test_manager_leaves_requests_and_history_use_team_scope():
    company_id = uuid.uuid4()
    mgr_user_id = uuid.uuid4()
    ruble_emp_id = uuid.uuid4()

    mock_db = AsyncMock()
    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(mgr_user_id),
        "company_id": str(company_id),
        "role": RoleEnum.MANAGER.value,
    }

    try:
        with (
            patch("app.api.v1.manager.leaves._get_manager_team_scope", new=AsyncMock(return_value={ruble_emp_id})),
            patch("app.api.v1.manager.leaves.LeaveService") as mock_svc_cls,
        ):
            mock_svc_cls.return_value.get_all_leave_requests = AsyncMock(return_value=([], 0))
            client = TestClient(app)

            req_resp = client.get("/api/v1/manager/leaves/requests")
            assert req_resp.status_code == 200, req_resp.text
            assert mock_svc_cls.return_value.get_all_leave_requests.call_args.kwargs["team_employee_ids"] == {ruble_emp_id}

            hist_resp = client.get("/api/v1/manager/leaves/history")
            assert hist_resp.status_code == 200, hist_resp.text
            assert mock_svc_cls.return_value.get_all_leave_requests.call_args.kwargs["team_employee_ids"] == {ruble_emp_id}
    finally:
        app.dependency_overrides.clear()


def test_managers_team_endpoint_returns_reporting_team_with_limit():
    company_id = uuid.uuid4()
    mgr_user_id = uuid.uuid4()
    ruble_emp = SimpleNamespace(
        id=uuid.uuid4(),
        employee_id="EMP500",
        first_name="Ruble",
        last_name="Thakur",
        company_email="ruble@ofc360.com",
        personal_email="ruble@gmail.com",
        department="QA",
        designation="QA Engineer",
        status="ACTIVE",
    )

    mock_db = AsyncMock()
    res_emps = MagicMock()
    res_emps.scalars.return_value.all.return_value = [ruble_emp]
    mock_db.execute = AsyncMock(return_value=res_emps)

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(mgr_user_id),
        "company_id": str(company_id),
        "role": RoleEnum.MANAGER.value,
    }

    try:
        with patch(
            "app.api.v1.manager.approvals._resolve_manager_team_ids",
            new=AsyncMock(return_value={ruble_emp.id}),
        ):
            client = TestClient(app)
            resp = client.get("/api/v1/managers/team?limit=500")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert len(data) == 1
        assert data[0]["name"] == "Ruble Thakur"
        assert data[0]["id"] == str(ruble_emp.id)
    finally:
        app.dependency_overrides.clear()
