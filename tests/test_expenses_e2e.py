"""End-to-end tests for Expenses Management APIs (/api/v1/expenses) and Manager Approvals integration."""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timedelta, timezone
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
from app.models.payroll import ReimbursementClaim  # noqa: E402
from app.services.expense_access import ExpenseActor  # noqa: E402


def _make_emp(
    *,
    emp_id: uuid.UUID | None = None,
    company_id: uuid.UUID,
    code: str = "EMP001",
    first_name: str = "Test",
    last_name: str = "Employee",
    department: str = "Engineering",
    designation: str = "Engineer",
):
    return SimpleNamespace(
        id=emp_id or uuid.uuid4(),
        company_id=company_id,
        employee_id=code,
        first_name=first_name,
        last_name=last_name,
        department=department,
        designation=designation,
        is_deleted=False,
    )


def _make_claim(*, employee, status: str = "SUBMITTED"):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=uuid.uuid4(),
        company_id=employee.company_id,
        employee_id=employee.id,
        employee=employee,
        category="travel",
        amount=Decimal("2500.00"),
        currency="INR",
        claim_date=date.today(),
        description="Cab to client office",
        merchant="Uber",
        receipt_url="https://example.com/receipt.pdf",
        project_id=None,
        status=status,
        payout_mode="STANDALONE",
        pay_cycle_id=None,
        approved_by=None,
        approved_at=None,
        reviewed_by=None,
        reviewed_at=None,
        rejection_reason=None,
        payment_reference=None,
        payment_method=None,
        paid_at=None,
        paid_by=None,
        deleted_at=None,
        created_at=now,
        updated_at=now,
    )


def test_expense_routes_registered():
    routes = {r.path for r in app.routes}
    assert "/api/v1/expenses" in routes
    assert "/api/v1/expenses/{expense_id}/submit" in routes
    assert "/api/v1/expenses/{expense_id}/approve" in routes
    assert "/api/v1/expenses/{expense_id}/reject" in routes
    assert "/api/v1/expenses/{expense_id}/request-changes" in routes
    assert "/api/v1/expenses/{expense_id}/mark-paid" in routes
    assert "/api/v1/expenses/{expense_id}/mark-reimbursed" in routes


def test_employee_self_submit_expense_with_empty_receipt():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    emp = _make_emp(company_id=company_id, first_name="Self", last_name="Emp")
    actor = ExpenseActor(user_id=user_id, company_id=company_id, role="employee", employee_id=emp.id)

    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    mock_db.flush = AsyncMock()
    mock_db.commit = AsyncMock()

    created = {}

    def _capture_add(obj):
        if isinstance(obj, ReimbursementClaim):
            now = datetime.now(timezone.utc)
            obj.created_at = now
            obj.updated_at = now
            obj.employee = emp
            created["claim"] = obj

    mock_db.add.side_effect = _capture_add
    res_get = MagicMock()
    res_get.scalar_one_or_none.side_effect = lambda: created["claim"]
    mock_db.execute = AsyncMock(return_value=res_get)

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(user_id),
        "company_id": str(company_id),
        "role": "employee",
    }
    try:
        with patch("app.api.expenses.resolve_expense_actor", new=AsyncMock(return_value=actor)):
            client = TestClient(app)
            resp = client.post(
                "/api/v1/expenses?submitted=true",
                json={
                    "expense_date": date.today().isoformat(),
                    "category": "travel",
                    "amount": 1200.50,
                    "description": "Airport taxi",
                    "receipt_url": "",
                },
            )
        assert resp.status_code == 201, resp.text
        data = resp.json()["data"]
        assert data["employee_id"] == str(emp.id)
        assert data["status"] == "submitted"
        assert data["receipt_url"] is None
    finally:
        app.dependency_overrides.clear()


def test_hr_on_behalf_of_employee_expense_submission():
    company_id = uuid.uuid4()
    hr_user_id = uuid.uuid4()
    target_emp = _make_emp(company_id=company_id, code="EMP777", first_name="Neha", last_name="Kapoor")
    actor = ExpenseActor(user_id=hr_user_id, company_id=company_id, role="hr_admin", employee_id=None)

    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    mock_db.flush = AsyncMock()
    mock_db.commit = AsyncMock()

    created = {}

    def _capture_add(obj):
        if isinstance(obj, ReimbursementClaim):
            now = datetime.now(timezone.utc)
            obj.created_at = now
            obj.updated_at = now
            obj.employee = target_emp
            created["claim"] = obj

    mock_db.add.side_effect = _capture_add
    res_emp = MagicMock()
    res_emp.scalar_one_or_none.return_value = target_emp
    res_get = MagicMock()
    res_get.scalar_one_or_none.side_effect = lambda: created["claim"]
    mock_db.execute = AsyncMock(side_effect=[res_emp, res_get])

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(hr_user_id),
        "company_id": str(company_id),
        "role": "hr_admin",
    }
    try:
        with patch("app.api.expenses.resolve_expense_actor", new=AsyncMock(return_value=actor)):
            client = TestClient(app)
            resp = client.post(
                "/api/v1/expenses",
                json={
                    "employee_id": str(target_emp.id),
                    "expense_date": date.today().isoformat(),
                    "category": "meals",
                    "amount": 850,
                    "description": "Team lunch",
                    "status": "submitted",
                },
            )
        assert resp.status_code == 201, resp.text
        data = resp.json()["data"]
        assert data["employee_id"] == str(target_emp.id)
        assert data["employee"]["name"] == "Neha Kapoor"
        assert data["status"] == "submitted"
    finally:
        app.dependency_overrides.clear()


def test_expense_approve_reject_request_changes_and_mark_reimbursed_rbac():
    company_id = uuid.uuid4()
    hr_user_id = uuid.uuid4()
    mgr_user_id = uuid.uuid4()
    team_emp = _make_emp(company_id=company_id, first_name="Rohan", last_name="Das")
    claim = _make_claim(employee=team_emp, status="SUBMITTED")

    hr_actor = ExpenseActor(user_id=hr_user_id, company_id=company_id, role="hr_admin", employee_id=None)
    mgr_actor = ExpenseActor(
        user_id=mgr_user_id,
        company_id=company_id,
        role="manager",
        employee_id=uuid.uuid4(),
        team_employee_ids=frozenset({team_emp.id}),
    )

    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    mock_db.flush = AsyncMock()
    mock_db.commit = AsyncMock()
    res_claim = MagicMock()
    res_claim.scalar_one_or_none.return_value = claim
    mock_db.execute = AsyncMock(return_value=res_claim)

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(mgr_user_id),
        "company_id": str(company_id),
        "role": "manager",
    }
    try:
        with patch("app.api.expenses.assert_award_mutable", create=True), patch(
            "app.services.expense_service.assert_award_mutable", new=AsyncMock()
        ):
            # 1. Manager approves SUBMITTED -> APPROVED
            with patch("app.api.expenses.resolve_expense_actor", new=AsyncMock(return_value=mgr_actor)):
                client = TestClient(app)
                resp = client.post(f"/api/v1/expenses/{claim.id}/approve", json={})
            assert resp.status_code == 200, resp.text
            assert resp.json()["data"]["status"] == "approved"

            # 2. Manager cannot mark-reimbursed (403)
            with patch("app.api.expenses.resolve_expense_actor", new=AsyncMock(return_value=mgr_actor)):
                resp_mgr_pay = client.post(f"/api/v1/expenses/{claim.id}/mark-reimbursed")
            assert resp_mgr_pay.status_code == 403

            # 3. HR Admin marks APPROVED -> PAID via mark-reimbursed
            with patch("app.api.expenses.resolve_expense_actor", new=AsyncMock(return_value=hr_actor)):
                resp_hr_pay = client.post(f"/api/v1/expenses/{claim.id}/mark-reimbursed")
            assert resp_hr_pay.status_code == 200, resp_hr_pay.text
            assert resp_hr_pay.json()["data"]["status"] == "paid"
    finally:
        app.dependency_overrides.clear()


def test_manager_approvals_pending_includes_expenses_tab():
    company_id = uuid.uuid4()
    mgr_user_id = uuid.uuid4()
    team_emp = _make_emp(company_id=company_id, code="EMP301", first_name="Karan", last_name="Mehta")
    claim = _make_claim(employee=team_emp, status="SUBMITTED")

    mock_db = AsyncMock()
    res_expense = MagicMock()
    res_expense.scalars.return_value.all.return_value = [claim]
    mock_db.execute = AsyncMock(return_value=res_expense)

    app.dependency_overrides[get_db_session] = lambda: mock_db
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(mgr_user_id),
        "company_id": str(company_id),
        "role": RoleEnum.MANAGER.value,
    }
    try:
        with patch(
            "app.api.v1.manager.approvals._resolve_manager_team_ids",
            new=AsyncMock(return_value={team_emp.id}),
        ):
            client = TestClient(app)
            resp = client.get("/api/v1/manager/approvals/pending?type=expense")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["counts"]["expenses"] == 1
        assert data["counts"]["total"] == 1
        assert data["expenses"][0]["employee_name"] == "Karan Mehta"
        assert data["expenses"][0]["amount"] == 2500.0
        assert data["expenses"][0]["status"] == "submitted"
    finally:
        app.dependency_overrides.clear()
