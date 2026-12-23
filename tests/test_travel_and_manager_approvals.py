"""Tests for Travel Management stage transitions, creation on behalf of employees, and Manager Approvals Pending API."""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.core.rbac import RoleEnum  # noqa: E402
from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_company, get_current_user_claims  # noqa: E402
from app.models.travel import TravelRequest  # noqa: E402


def _make_emp(
    *,
    emp_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    company_id: uuid.UUID,
    code: str = "EMP001",
    first_name: str = "Test",
    last_name: str = "Employee",
    department: str = "Engineering",
    manager_id: uuid.UUID | None = None,
    reporting_manager_id: uuid.UUID | None = None,
):
    return SimpleNamespace(
        id=emp_id or uuid.uuid4(),
        user_id=user_id or uuid.uuid4(),
        company_id=company_id,
        employee_id=code,
        first_name=first_name,
        last_name=last_name,
        department=department,
        manager_id=manager_id,
        reporting_manager_id=reporting_manager_id,
        is_deleted=False,
        is_active=True,
        status="ACTIVE",
    )


def _make_travel(
    *,
    travel_id: uuid.UUID | None = None,
    employee,
    status: str = "manager-review",
    purpose: str = "Client Visit",
    destination: str = "Mumbai",
):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=travel_id or uuid.uuid4(),
        employee_id=employee.id,
        employee=employee,
        type="domestic",
        purpose=purpose,
        destination=destination,
        travel_date=date.today() + timedelta(days=5),
        return_date=date.today() + timedelta(days=7),
        budget=Decimal("12000.00"),
        currency="INR",
        status=status,
        hotel="Taj",
        transportation="Flight",
        history=[],
        created_at=now,
        updated_at=now,
    )


def test_routes_registered():
    routes = {r.path for r in app.routes}
    assert "/api/v1/travel/{id}/stage" in routes
    assert "/api/v2/travel/{id}/stage" in routes
    assert "/api/v1/travel" in routes
    assert "/api/v1/manager/approvals/pending" in routes


def test_hr_admin_creates_travel_for_another_employee_and_defaults_to_manager_review():
    company_id = uuid.uuid4()
    hr_user_id = uuid.uuid4()
    hr_emp = _make_emp(
        user_id=hr_user_id,
        company_id=company_id,
        code="HR001",
        first_name="Vinit",
        last_name="Sharma",
    )
    target_emp = _make_emp(
        company_id=company_id,
        code="EMP102",
        first_name="Aarav",
        last_name="Patel",
    )

    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    mock_db.commit = AsyncMock()

    created_obj = {}

    def _capture_add(obj):
        if isinstance(obj, TravelRequest):
            if obj.id is None:
                obj.id = uuid.uuid4()
            now = datetime.now(timezone.utc)
            obj.created_at = now
            obj.updated_at = now
            obj.employee = target_emp
            created_obj["travel"] = obj

    mock_db.add.side_effect = _capture_add

    # First execute: _resolve_target_employee_for_create -> target_emp
    # Second execute: reload TravelRequest with selectinload -> created_obj["travel"]
    res_target = MagicMock()
    res_target.scalar_one_or_none.return_value = target_emp

    res_reload = MagicMock()
    res_reload.scalar_one.side_effect = lambda: created_obj["travel"]

    mock_db.execute = AsyncMock(side_effect=[res_target, res_reload])

    claims = {"sub": str(hr_user_id), "company_id": str(company_id), "role": RoleEnum.HR_ADMIN.value}
    company = SimpleNamespace(id=company_id, name="Test Co")

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_current_company] = lambda: company

    try:
        with patch("app.api.v2.travel_api.EmployeeRepository") as mock_repo_cls:
            mock_repo_cls.return_value.get_by_user_id = AsyncMock(return_value=hr_emp)
            client = TestClient(app)
            resp = client.post(
                "/api/v1/travel",
                json={
                    "type": "domestic",
                    "purpose": "Onsite kickoff",
                    "destination": "Bengaluru",
                    "travel_date": (date.today() + timedelta(days=3)).isoformat(),
                    "return_date": (date.today() + timedelta(days=5)).isoformat(),
                    "budget": 15000,
                    "currency": "INR",
                    "employee_id": str(target_emp.id),
                    "employee_name": "Aarav Patel",
                },
            )
        assert resp.status_code == 201, resp.text
        data = resp.json()["data"]
        assert data["employee_id"] == str(target_emp.id)
        assert data["employee_name"] == "Aarav Patel"
        assert data["status"] == "manager-review"
    finally:
        app.dependency_overrides.clear()


def test_employee_cannot_create_travel_for_another_employee():
    company_id = uuid.uuid4()
    emp_user_id = uuid.uuid4()
    emp = _make_emp(user_id=emp_user_id, company_id=company_id, first_name="Self", last_name="User")
    other_id = uuid.uuid4()

    mock_db = AsyncMock()
    claims = {"sub": str(emp_user_id), "company_id": str(company_id), "role": RoleEnum.EMPLOYEE.value}
    company = SimpleNamespace(id=company_id, name="Test Co")

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_current_company] = lambda: company

    try:
        with patch("app.api.v2.travel_api.EmployeeRepository") as mock_repo_cls:
            mock_repo_cls.return_value.get_by_user_id = AsyncMock(return_value=emp)
            client = TestClient(app)
            resp = client.post(
                "/api/v1/travel",
                json={
                    "type": "domestic",
                    "purpose": "Conference",
                    "destination": "Delhi",
                    "travel_date": (date.today() + timedelta(days=3)).isoformat(),
                    "return_date": (date.today() + timedelta(days=5)).isoformat(),
                    "budget": 5000,
                    "employee_id": str(other_id),
                },
            )
        assert resp.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_travel_stage_endpoint_manager_can_approve_and_reject_team_request():
    company_id = uuid.uuid4()
    mgr_user_id = uuid.uuid4()
    mgr_emp = _make_emp(user_id=mgr_user_id, company_id=company_id, first_name="Manager", last_name="One")
    team_emp = _make_emp(
        company_id=company_id,
        first_name="Team",
        last_name="Member",
        reporting_manager_id=mgr_emp.id,
    )
    travel = _make_travel(employee=team_emp, status="manager-review")

    mock_db = AsyncMock()
    mock_db.commit = AsyncMock()

    res_fetch = MagicMock()
    res_fetch.scalar_one_or_none.return_value = travel

    res_chain = MagicMock()
    res_chain.first.return_value = (mgr_emp.id, None)

    res_reload = MagicMock()
    res_reload.scalar_one.return_value = travel

    mock_db.execute = AsyncMock(side_effect=[res_fetch, res_chain, res_reload])

    claims = {"sub": str(mgr_user_id), "company_id": str(company_id), "role": RoleEnum.MANAGER.value}
    company = SimpleNamespace(id=company_id, name="Test Co")

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_current_company] = lambda: company

    try:
        with patch("app.api.v2.travel_api.EmployeeRepository") as mock_repo_cls:
            mock_repo_cls.return_value.get_by_user_id = AsyncMock(return_value=mgr_emp)
            client = TestClient(app)
            resp = client.post(
                f"/api/v1/travel/{travel.id}/stage",
                json={"stage": "approved", "note": "Approved by manager"},
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["status"] == "approved"
    finally:
        app.dependency_overrides.clear()


def test_travel_stage_endpoint_blocks_employee_self_approval():
    company_id = uuid.uuid4()
    emp_user_id = uuid.uuid4()
    emp = _make_emp(user_id=emp_user_id, company_id=company_id, first_name="Self", last_name="User")
    travel = _make_travel(employee=emp, status="manager-review")

    mock_db = AsyncMock()
    res_fetch = MagicMock()
    res_fetch.scalar_one_or_none.return_value = travel
    mock_db.execute = AsyncMock(return_value=res_fetch)

    claims = {"sub": str(emp_user_id), "company_id": str(company_id), "role": RoleEnum.EMPLOYEE.value}
    company = SimpleNamespace(id=company_id, name="Test Co")

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_current_company] = lambda: company

    try:
        with patch("app.api.v2.travel_api.EmployeeRepository") as mock_repo_cls:
            mock_repo_cls.return_value.get_by_user_id = AsyncMock(return_value=emp)
            client = TestClient(app)
            resp = client.post(
                f"/api/v1/travel/{travel.id}/stage",
                json={"stage": "approved"},
            )
        assert resp.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_manager_approvals_pending_returns_team_travel_and_leaves():
    company_id = uuid.uuid4()
    mgr_user_id = uuid.uuid4()
    mgr_emp = _make_emp(user_id=mgr_user_id, company_id=company_id, first_name="Manager", last_name="One")
    team_emp = _make_emp(
        company_id=company_id,
        code="EMP200",
        first_name="Riya",
        last_name="Verma",
        reporting_manager_id=mgr_emp.id,
    )
    travel = _make_travel(employee=team_emp, status="manager-review", destination="Pune")
    now = datetime.now(timezone.utc)
    leave = SimpleNamespace(
        id=uuid.uuid4(),
        employee_id=team_emp.id,
        employee=team_emp,
        leave_type="Casual Leave",
        start_date=date.today() + timedelta(days=2),
        end_date=date.today() + timedelta(days=3),
        total_days=Decimal("2.0"),
        reason="Family function",
        status="PENDING",
        created_at=now,
        updated_at=now,
    )

    mock_db = AsyncMock()
    res_travel = MagicMock()
    res_travel.scalars.return_value.all.return_value = [travel]
    res_leave = MagicMock()
    res_leave.scalars.return_value.all.return_value = [leave]
    res_expense = MagicMock()
    res_expense.scalars.return_value.all.return_value = []
    res_shift_change = MagicMock()
    res_shift_change.all.return_value = []
    res_timesheet = MagicMock()
    res_timesheet.scalars.return_value.all.return_value = []
    mock_db.execute = AsyncMock(side_effect=[res_travel, res_leave, res_expense, res_shift_change, res_timesheet])

    claims = {"sub": str(mgr_user_id), "company_id": str(company_id), "role": RoleEnum.MANAGER.value}
    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: claims

    try:
        with patch(
            "app.api.v1.manager.approvals._resolve_manager_team_ids",
            new=AsyncMock(return_value={team_emp.id}),
        ):
            client = TestClient(app)
            resp = client.get("/api/v1/manager/approvals/pending")
        assert resp.status_code == 200, resp.text
        payload = resp.json()["data"]
        assert payload["counts"]["travel"] == 1
        assert payload["counts"]["leaves"] == 1
        assert payload["counts"]["total"] == 2
        assert payload["travel"][0]["destination"] == "Pune"
        assert payload["travel"][0]["employee_name"] == "Riya Verma"
        assert payload["travel"][0]["status"] == "manager-review"
    finally:
        app.dependency_overrides.clear()


def test_manager_approvals_pending_rejects_employee_role():
    company_id = uuid.uuid4()
    claims = {"sub": str(uuid.uuid4()), "company_id": str(company_id), "role": RoleEnum.EMPLOYEE.value}
    mock_db = AsyncMock()
    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: claims

    try:
        client = TestClient(app)
        resp = client.get("/api/v1/manager/approvals/pending")
        assert resp.status_code == 403
    finally:
        app.dependency_overrides.clear()
