"""Isolated PostgreSQL 18 regression & security tests for the AI Leave Assistant module."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import tempfile
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.exceptions import LLMUnavailableError
from app.core.security import create_access_token, hash_password
from app.db.base import Base, tenant_id_ctx
from app.db.database import get_db_session
from app.main import app as fastapi_app
import app.models  # noqa: F401
from app.models.calendar.holiday import HolidayCalendar
from app.models.company import Company
from app.models.core_modules import AIInteraction, Holiday
from app.models.employee import Employee
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.leave import CompOffLedger, LeaveRequest
from app.models.leave_balance import LeaveBalance
from app.models.onboarding import CompanySettings, LeavePolicy
from app.models.settings_models import LeaveSettings
from app.models.shift import EmployeeShiftAssignment, Shift
from app.models.user import OFFICIAL_SUPER_ADMIN_EMAIL, User, UserRole
from fastapi.openapi.utils import get_openapi

pytestmark = pytest.mark.asyncio

PG_BIN = Path(r"C:\Program Files\PostgreSQL\18\bin")
KEY_NEW = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"

# Known hardcoded legacy mock values that must never appear in empty/unseeded payloads
LEGACY_MOCK_STRINGS = (
    "August 15 - Independence Day",
    "91.5",
    "94.2",
    "112.5",
    "4.5",
    "92.4",
    "Morning Shift (9 AM - 6 PM)",
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _pg_ctl(pgdata: Path, args: list[str], *, check: bool = True) -> None:
    subprocess.run(
        [str(PG_BIN / "pg_ctl.exe"), "-D", str(pgdata), *args],
        check=check,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest_asyncio.fixture(scope="module")
async def pg_cluster_info():
    if not (PG_BIN / "initdb.exe").exists():
        pytest.skip("PostgreSQL 18 binaries not available for isolated PG test cluster")

    port = _free_port()
    tmp_dir = Path(tempfile.mkdtemp(prefix="pg_ai_leave_"))
    pgdata = tmp_dir / "pgdata"
    logfile = tmp_dir / "pg.log"
    db_name = "ofc360_ai_leave_test"

    subprocess.run(
        [str(PG_BIN / "initdb.exe"), "-D", str(pgdata), "-U", "postgres", "-A", "trust", "--encoding=UTF8", "-N"],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _pg_ctl(pgdata, ["-l", str(logfile), "-o", f"-p {port} -F", "start"], check=True)
    try:
        subprocess.run(
            [str(PG_BIN / "createdb.exe"), "-h", "127.0.0.1", "-p", str(port), "-U", "postgres", db_name],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        url = f"postgresql+asyncpg://postgres:postgres@127.0.0.1:{port}/{db_name}"
        eng = create_async_engine(url, poolclass=NullPool)
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await eng.dispose()
        yield {"url": url, "port": port}
    finally:
        _pg_ctl(pgdata, ["stop", "-m", "immediate"], check=False)
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest_asyncio.fixture
async def pg_ctx(pg_cluster_info, monkeypatch):
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_KEY", SecretStr(KEY_NEW))
    monkeypatch.setenv("FIELD_ENCRYPTION_KEY", KEY_NEW)

    eng = create_async_engine(pg_cluster_info["url"], pool_size=5, max_overflow=5)
    sf = async_sessionmaker(eng, expire_on_commit=False, class_=AsyncSession)

    async def _override_get_db():
        async with sf() as s:
            try:
                yield s
            finally:
                tenant_id_ctx.set(None)

    fastapi_app.dependency_overrides[get_db_session] = _override_get_db
    try:
        async with sf() as s:
            yield s, sf
    finally:
        fastapi_app.dependency_overrides.pop(get_db_session, None)
        tenant_id_ctx.set(None)
        await eng.dispose()


async def _make_company(session: AsyncSession, name: str) -> Company:
    company = Company(id=uuid.uuid4(), name=name)
    session.add(company)
    await session.flush()
    return company


async def _make_user(
    session: AsyncSession,
    *,
    company_id: uuid.UUID | None,
    role: UserRole | str,
    name: str,
    email: str | None = None,
) -> User:
    role_val = role.value if hasattr(role, "value") else str(role)
    resolved_email = email or (
        OFFICIAL_SUPER_ADMIN_EMAIL
        if role_val == UserRole.SUPER_ADMIN.value
        else f"{name.lower().replace(' ', '.')}.{uuid.uuid4().hex[:6]}@leave.test"
    )
    user = User(
        id=uuid.uuid4(),
        company_id=company_id,
        name=name,
        email=resolved_email,
        phone=f"9{uuid.uuid4().int % 10**9:09d}",
        password_hash=hash_password("StrongPass!123"),
        is_active=True,
        is_verified=True,
        is_deleted=False,
        account_status="ACTIVE",
        role=role_val,
    )
    session.add(user)
    await session.flush()
    return user


async def _make_employee(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    user: User,
    emp_code: str,
    first_name: str,
    last_name: str,
    department: str = "Engineering",
    designation: str = "Software Engineer",
    reporting_manager_id: uuid.UUID | None = None,
    joining_date: date | None = None,
) -> Employee:
    emp = Employee(
        id=uuid.uuid4(),
        company_id=company_id,
        user_id=user.id,
        employee_id=emp_code,
        first_name=first_name,
        last_name=last_name,
        personal_email=f"{emp_code.lower()}.{uuid.uuid4().hex[:4]}@leave.test",
        phone=f"8{uuid.uuid4().int % 10**9:09d}",
        department=department,
        designation=designation,
        joining_date=joining_date or date(2024, 1, 15),
        status="ACTIVE",
        is_deleted=False,
        reporting_manager_id=reporting_manager_id,
        manager_id=reporting_manager_id,
    )
    session.add(emp)
    await session.flush()
    return emp


def _auth_headers(user: User, role_override: str | None = None) -> dict[str, str]:
    role_str = role_override or (user.role.value if hasattr(user.role, "value") else str(user.role))
    tok = create_access_token(
        subject=str(user.id),
        claims={
            "role": role_str,
            "company_id": str(user.company_id) if user.company_id else None,
            "email": user.email,
        },
    )
    return {"Authorization": f"Bearer {tok}"}


def _next_monday(after: date | None = None) -> date:
    base = (after or date.today()) + timedelta(days=7)
    offset = (0 - base.weekday()) % 7
    return base + timedelta(days=offset)


class _StubLLMClient:
    def __init__(self, *, chat_resp: str = "", complete_resp: str = "", raise_exc: Exception | None = None):
        self.chat_resp = chat_resp
        self.complete_resp = complete_resp
        self.raise_exc = raise_exc
        self.last_chat_messages: list[dict[str, str]] = []

    async def chat(self, messages: Any = None, *args: Any, **kwargs: Any) -> str:
        if isinstance(messages, list):
            self.last_chat_messages = messages
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.chat_resp

    async def complete(self, *args: Any, **kwargs: Any) -> str:
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.complete_resp


async def test_leave_assistant_routes_registered_in_openapi() -> None:
    """Verify canonical /api/v1/ai/leave-assistant and all related routes are mounted and valid."""
    leave_routes = [r for r in fastapi_app.routes if "leave" in getattr(r, "path", "").lower()]
    schema = get_openapi(title="OFC360 Leave Audit", version="1.0", routes=leave_routes)
    paths = set(schema["paths"].keys())

    required_paths = {
        "/api/v1/ai/leave-assistant",
        "/api/v1/ai/leave-assistant/eligibility",
        "/api/v1/ai/leave-assistant/chat",
        "/api/v1/ai/leave-assistant/history",
        "/api/v1/ai/leave/dashboard",
        "/api/v1/ai/leave/forecast",
        "/api/v1/ai/leave/distribution",
        "/api/v1/ai/leave/approval-suggestions",
        "/api/v1/ai/leave/conflicts",
        "/api/v1/ai/leave/team-availability",
        "/api/v1/ai/leave/trends",
        "/api/v1/ai/leave/analytics",
        "/api/v1/ai/leave/analyze",
        "/api/v1/ai-hub/leave-assistant",
        "/api/v1/ai-hub/leave-assistant/analyze",
        "/api/v1/ai-hub/leave-assistant/forecast",
        "/api/v1/leave-assistant/",
        "/api/v1/leave-assistant/query",
        "/api/v1/leave-assistant/apply",
        "/api/v1/leave-assistant/history",
    }
    missing = required_paths - paths
    assert not missing, f"Missing expected leave assistant OpenAPI routes: {missing}"


async def test_rbac_auth_and_self_scoping(pg_ctx) -> None:
    """Verify 401/403 enforcement and strict personal vs manager vs company data scoping."""
    session, _ = pg_ctx
    company = await _make_company(session, "Apex Robotics")
    hr_user = await _make_user(session, company_id=company.id, role=UserRole.HR_ADMIN, name="HR Apex")
    mgr_user = await _make_user(session, company_id=company.id, role=UserRole.MANAGER, name="Mgr Apex")
    emp1_user = await _make_user(session, company_id=company.id, role=UserRole.EMPLOYEE, name="Emp One")
    emp2_user = await _make_user(session, company_id=company.id, role=UserRole.EMPLOYEE, name="Emp Two")
    sales_user = await _make_user(session, company_id=company.id, role=UserRole.EMPLOYEE, name="Sales Rep")
    it_user = await _make_user(session, company_id=company.id, role=UserRole.IT_ADMIN, name="IT Admin")
    super_user = await _make_user(session, company_id=None, role=UserRole.SUPER_ADMIN, name="Super Admin")

    mgr_emp = await _make_employee(
        session, company_id=company.id, user=mgr_user, emp_code="MGR-01", first_name="Maya", last_name="Lead", department="Engineering"
    )
    emp1 = await _make_employee(
        session, company_id=company.id, user=emp1_user, emp_code="ENG-01", first_name="Aarav", last_name="Dev", department="Engineering", reporting_manager_id=mgr_emp.id
    )
    emp2 = await _make_employee(
        session, company_id=company.id, user=emp2_user, emp_code="ENG-02", first_name="Priya", last_name="QA", department="Engineering", reporting_manager_id=mgr_emp.id
    )
    sales_emp = await _make_employee(
        session, company_id=company.id, user=sales_user, emp_code="SLS-01", first_name="Vikram", last_name="Sales", department="Sales", reporting_manager_id=None
    )

    monday = _next_monday()
    lr_emp1 = LeaveRequest(
        id=uuid.uuid4(),
        employee_id=emp1.id,
        leave_type="CASUAL",
        start_date=monday,
        end_date=monday + timedelta(days=1),
        total_days=Decimal("2.0"),
        reason="Family event in Pune",
        status="PENDING",
    )
    lr_emp2 = LeaveRequest(
        id=uuid.uuid4(),
        employee_id=emp2.id,
        leave_type="SICK",
        start_date=monday + timedelta(days=1),
        end_date=monday + timedelta(days=2),
        total_days=Decimal("2.0"),
        reason="Dental surgery recovery",
        status="PENDING",
    )
    lr_sales = LeaveRequest(
        id=uuid.uuid4(),
        employee_id=sales_emp.id,
        leave_type="EARNED",
        start_date=monday,
        end_date=monday + timedelta(days=2),
        total_days=Decimal("3.0"),
        reason="Sales offsite rest",
        status="PENDING",
    )
    session.add_all([lr_emp1, lr_emp2, lr_sales])
    session.add_all([
        EmployeeLeavePolicy(employee_id=emp1.id, leave_type="CASUAL", total_days=12, used_days=2),
        EmployeeLeavePolicy(employee_id=emp2.id, leave_type="SICK", total_days=8, used_days=1),
        EmployeeLeavePolicy(employee_id=sales_emp.id, leave_type="EARNED", total_days=15, used_days=0),
    ])
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        # 1. Unauthenticated -> 401
        r_unauth = await client.get("/api/v1/ai/leave-assistant")
        assert r_unauth.status_code == 401

        r_core_unauth = await client.get("/api/v1/leave-assistant/")
        assert r_core_unauth.status_code == 401

        # 2. Forbidden roles -> 403
        for denied_user in (it_user, super_user):
            r_denied = await client.get("/api/v1/ai/leave-assistant", headers=_auth_headers(denied_user))
            assert r_denied.status_code == 403

        # 3. Employee -> 200 OK with strict self-scope
        r_emp = await client.get("/api/v1/ai/leave-assistant", headers=_auth_headers(emp1_user))
        assert r_emp.status_code == 200
        emp_payload = r_emp.json()["data"]
        assert emp_payload["scope"] == "self"
        assert emp_payload["can_approve"] is False
        assert emp_payload["can_view_team"] is False
        assert emp_payload["pending_suggestions"] == []
        assert emp_payload["conflicts"] == []
        assert emp_payload["team_availability"] is None
        upcoming_emp_ids = {item["employee_id"] for item in emp_payload["upcoming_leaves"]}
        assert upcoming_emp_ids == {str(emp1.id)}
        assert "Aarav" in json.dumps(emp_payload)
        assert "Vikram" not in json.dumps(emp_payload)
        assert "Priya" not in json.dumps(emp_payload)

        # Employee blocked from team/approval endpoints and colleague resources
        for url in (
            "/api/v1/ai/leave/approval-suggestions",
            "/api/v1/ai/leave/conflicts",
            "/api/v1/ai/leave/team-availability",
        ):
            assert (await client.get(url, headers=_auth_headers(emp1_user))).status_code == 403

        assert (
            await client.post(
                "/api/v1/ai/leave/analyze",
                json={"leave_request_id": str(lr_emp1.id)},
                headers=_auth_headers(emp1_user),
            )
        ).status_code == 403
        assert (
            await client.post(
                "/api/v1/ai-hub/leave-assistant/analyze",
                json={"timeframe": "30d"},
                headers=_auth_headers(emp1_user),
            )
        ).status_code == 403
        assert (
            await client.get(f"/api/v1/ai/leave/request/{lr_emp2.id}", headers=_auth_headers(emp1_user))
        ).status_code == 404
        assert (
            await client.get(f"/api/v1/ai/leave/request/{lr_emp1.id}", headers=_auth_headers(emp1_user))
        ).status_code == 200
        assert (
            await client.post(
                "/api/v1/ai/leave-assistant/eligibility",
                json={
                    "leave_type": "CASUAL",
                    "start_date": monday.isoformat(),
                    "end_date": monday.isoformat(),
                    "employee_id": str(emp2.id),
                },
                headers=_auth_headers(emp1_user),
            )
        ).status_code == 403

        # 4. Manager -> sees reporting team (emp1, emp2, self), excludes unrelated Sales emp
        r_mgr = await client.get("/api/v1/ai/leave-assistant", headers=_auth_headers(mgr_user))
        assert r_mgr.status_code == 200
        mgr_payload = r_mgr.json()["data"]
        assert mgr_payload["scope"] == "team"
        assert mgr_payload["can_approve"] is True
        mgr_suggestion_emp_ids = {item["employee_id"] for item in mgr_payload["pending_suggestions"]}
        assert mgr_suggestion_emp_ids == {str(emp1.id), str(emp2.id)}
        assert "Vikram" not in json.dumps(mgr_payload)
        assert (
            await client.get(f"/api/v1/ai/leave/request/{lr_sales.id}", headers=_auth_headers(mgr_user))
        ).status_code == 404
        scoped_detail = await client.get(
            f"/api/v1/ai/leave/request/{lr_emp2.id}", headers=_auth_headers(mgr_user)
        )
        assert scoped_detail.status_code == 200
        assert scoped_detail.json()["data"]["reason"] == "Restricted to HR and the employee."
        assert "Dental surgery" not in json.dumps(scoped_detail.json())

        # 5. HR Admin -> company-wide scope including Engineering & Sales
        r_hr = await client.get("/api/v1/ai/leave-assistant", headers=_auth_headers(hr_user))
        assert r_hr.status_code == 200
        hr_payload = r_hr.json()["data"]
        assert hr_payload["scope"] == "company"
        hr_suggestion_emp_ids = {item["employee_id"] for item in hr_payload["pending_suggestions"]}
        assert hr_suggestion_emp_ids == {str(emp1.id), str(emp2.id), str(sales_emp.id)}


async def test_cross_tenant_isolation_and_empty_company_honesty(pg_ctx) -> None:
    """Ensure multi-tenant queries never leak across companies and empty companies return null/[] instead of fake defaults."""
    session, _ = pg_ctx
    co_a = await _make_company(session, "Tenant Alpha")
    co_b = await _make_company(session, "Tenant Beta")
    co_empty = await _make_company(session, "Brand New Startup")

    hr_a = await _make_user(session, company_id=co_a.id, role=UserRole.HR_ADMIN, name="HR Alpha")
    hr_b = await _make_user(session, company_id=co_b.id, role=UserRole.HR_ADMIN, name="HR Beta")
    emp_b_user = await _make_user(session, company_id=co_b.id, role=UserRole.EMPLOYEE, name="Beta Worker")
    hr_empty = await _make_user(session, company_id=co_empty.id, role=UserRole.HR_ADMIN, name="HR Empty")

    emp_b = await _make_employee(
        session, company_id=co_b.id, user=emp_b_user, emp_code="BET-01", first_name="SecretBeta", last_name="User", department="Finance"
    )
    session.add(
        LeavePolicy(
            id=uuid.uuid4(),
            company_id=co_b.id,
            name="Beta Secret Policy",
            days_allowed=21,
            leave_type="ANNUAL",
            status="ACTIVE",
        )
    )
    session.add(
        HolidayCalendar(
            id=uuid.uuid4(),
            company_id=co_b.id,
            holiday_name="Beta Founders Gala",
            holiday_date=date.today() + timedelta(days=10),
            holiday_type="COMPANY",
        )
    )
    lr_b = LeaveRequest(
        id=uuid.uuid4(),
        employee_id=emp_b.id,
        leave_type="ANNUAL",
        start_date=_next_monday(),
        end_date=_next_monday() + timedelta(days=1),
        total_days=Decimal("2.0"),
        reason="Beta confidential travel",
        status="PENDING",
    )
    session.add(lr_b)
    session.add(
        AIInteraction(
            id=uuid.uuid4(),
            company_id=co_b.id,
            user_id=hr_b.id,
            module="leave_assistant",
            prompt="Beta confidential question",
            response="Beta confidential response",
            model_name="qwen3:30b",
            tokens_used=12,
        )
    )
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        # Cross-tenant company_id param -> 403
        r_cross_q = await client.get(
            f"/api/v1/ai/leave-assistant?company_id={co_b.id}",
            headers=_auth_headers(hr_a),
        )
        assert r_cross_q.status_code == 403

        # Cross-tenant request detail -> 404
        r_cross_detail = await client.get(
            f"/api/v1/ai/leave/request/{lr_b.id}",
            headers=_auth_headers(hr_a),
        )
        assert r_cross_detail.status_code == 404

        # Alpha gets 200 OK with zero Beta data
        r_a = await client.get("/api/v1/ai/leave-assistant", headers=_auth_headers(hr_a))
        assert r_a.status_code == 200
        a_text = json.dumps(r_a.json())
        for secret in ("Beta Secret Policy", "Beta Founders Gala", "SecretBeta", "Beta confidential"):
            assert secret not in a_text

        # Empty brand-new company returns honest empty/null states and ZERO mock strings
        r_empty = await client.get("/api/v1/ai/leave-assistant", headers=_auth_headers(hr_empty))
        assert r_empty.status_code == 200
        empty_json = r_empty.json()
        empty_data = empty_json["data"]
        assert empty_data["has_data"] is False
        assert empty_data["distribution"] == []
        assert empty_data["forecast"] == []
        assert empty_data["conflicts"] == []
        assert empty_data["policies"] == []
        assert empty_data["balances"] == []
        assert empty_data["upcoming_holidays"] == []
        assert empty_data["upcoming_leaves"] == []
        assert empty_data["summary"]["teamAvailability"] is None
        assert empty_data["summary"]["averageApprovalTimeHours"] is None
        assert empty_data["team_availability"]["availability_percentage"] is None
        assert empty_data["utilization_analytics"]["overall_availability_rate"] is None

        serialized_empty = json.dumps(empty_json)
        for mock_str in LEGACY_MOCK_STRINGS:
            assert mock_str not in serialized_empty, f"Legacy mock leak found: {mock_str}"

        # AI Hub overview for empty company also returns honest NO_DATA & nulls
        r_hub_empty = await client.get("/api/v1/ai-hub/leave-assistant", headers=_auth_headers(hr_empty))
        assert r_hub_empty.status_code == 200
        hub_data = r_hub_empty.json()["data"]
        assert hub_data["hasData"] is False
        assert hub_data["totalLeaves"] == 0
        assert hub_data["teamAvailabilityPct"] is None
        assert hub_data["averageLeaveDays"] is None
        assert hub_data["peakLeaveRisk"] == "NO_DATA"


async def test_zero_balance_eligibility_holidays_shifts_and_conflicts(pg_ctx) -> None:
    """Verify real zero-balance eligibility, working days/holidays/weekly-offs, conflicts, and real Shift availability."""
    session, _ = pg_ctx
    co = await _make_company(session, "Precision Mfg")
    hr_user = await _make_user(session, company_id=co.id, role=UserRole.HR_ADMIN, name="HR Precision")
    mgr_user = await _make_user(session, company_id=co.id, role=UserRole.MANAGER, name="Mgr Precision")
    emp1_user = await _make_user(session, company_id=co.id, role=UserRole.EMPLOYEE, name="Zero Bal Emp")
    emp2_user = await _make_user(session, company_id=co.id, role=UserRole.EMPLOYEE, name="Peer Precision")

    mgr = await _make_employee(
        session, company_id=co.id, user=mgr_user, emp_code="PM-MGR", first_name="Rohan", last_name="Manager", department="Robotics"
    )
    emp1 = await _make_employee(
        session,
        company_id=co.id,
        user=emp1_user,
        emp_code="PM-01",
        first_name="Neha",
        last_name="ZeroBal",
        department="Robotics",
        reporting_manager_id=mgr.id,
        joining_date=date(2025, 6, 1),
    )
    emp2 = await _make_employee(
        session,
        company_id=co.id,
        user=emp2_user,
        emp_code="PM-02",
        first_name="Karan",
        last_name="Peer",
        department="Robotics",
        reporting_manager_id=mgr.id,
    )

    shift = Shift(
        id=uuid.uuid4(),
        company_id=co.id,
        code="RBT-DAY",
        name="Robotics Day Shift",
        start_time=time(8, 30),
        end_time=time(17, 30),
    )
    session.add(shift)
    await session.flush()
    session.add(
        EmployeeShiftAssignment(
            id=uuid.uuid4(),
            company_id=co.id,
            employee_id=emp1.id,
            shift_id=shift.id,
            effective_from=date(2025, 1, 1),
        )
    )
    session.add(
        CompanySettings(
            id=uuid.uuid4(),
            company_id=co.id,
            working_days=["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"],
        )
    )
    session.add(
        LeaveSettings(
            id=uuid.uuid4(),
            company_id=co.id,
            allow_half_day_leave=True,
            allow_negative_balance=False,
            require_manager_approval=True,
            max_consecutive_leave_days=5,
        )
    )
    session.add_all([
        LeavePolicy(id=uuid.uuid4(), company_id=co.id, name="Casual Leave", leave_type="CASUAL", days_allowed=6, status="ACTIVE"),
        LeavePolicy(id=uuid.uuid4(), company_id=co.id, name="Sick Leave", leave_type="SICK", days_allowed=10, status="ACTIVE"),
    ])
    # Zero remaining balance on CASUAL (5 total, 5 used -> 0 remaining); SICK has 4 days remaining minus 1 pending = 3 available
    session.add_all([
        EmployeeLeavePolicy(employee_id=emp1.id, leave_type="CASUAL", total_days=5, used_days=5),
        LeaveBalance(company_id=co.id, employee_id=emp1.id, leave_type="CASUAL", year=date.today().year, allocated_days=5, used_days=5, balance_days=0),
        EmployeeLeavePolicy(employee_id=emp1.id, leave_type="SICK", total_days=6, used_days=2),
    ])

    monday = _next_monday()
    tuesday_holiday = monday + timedelta(days=1)
    session.add(
        Holiday(
            id=uuid.uuid4(),
            company_id=co.id,
            name="Precision Safety Day",
            holiday_date=tuesday_holiday,
            type="COMPANY",
        )
    )
    # Manager already APPROVED on Wednesday, Peer already APPROVED Mon-Tue, Emp1 has a future PENDING SICK request later
    later_mon = monday + timedelta(days=21)
    session.add_all([
        LeaveRequest(
            id=uuid.uuid4(),
            employee_id=mgr.id,
            leave_type="EARNED",
            start_date=monday,
            end_date=monday + timedelta(days=2),
            total_days=Decimal("3.0"),
            reason="Manager training conference",
            status="APPROVED",
            reviewed_at=datetime.now(timezone.utc),
        ),
        LeaveRequest(
            id=uuid.uuid4(),
            employee_id=emp2.id,
            leave_type="CASUAL",
            start_date=monday,
            end_date=monday + timedelta(days=2),
            total_days=Decimal("2.0"),
            reason="Peer overlapping travel",
            status="APPROVED",
        ),
        LeaveRequest(
            id=uuid.uuid4(),
            employee_id=emp1.id,
            leave_type="SICK",
            start_date=later_mon,
            end_date=later_mon,
            total_days=Decimal("1.0"),
            reason="Routine checkup",
            status="PENDING",
        ),
    ])
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        # 1. Zero-balance check on CASUAL -> eligible=False with violation & remaining=0.0
        r_elig_zero = await client.post(
            "/api/v1/ai/leave-assistant/eligibility",
            json={
                "leave_type": "CASUAL",
                "start_date": monday.isoformat(),
                "end_date": (monday + timedelta(days=6)).isoformat(),  # Mon..Sun (includes Tue holiday + Sat/Sun weekly offs -> 4 working days)
            },
            headers=_auth_headers(emp1_user),
        )
        assert r_elig_zero.status_code == 200
        elig_zero = r_elig_zero.json()["data"]
        assert elig_zero["eligible"] is False
        assert elig_zero["available_balance"] == 0.0
        assert elig_zero["working_days_count"] == 4
        assert len(elig_zero["holidays_in_range"]) == 1
        assert elig_zero["holidays_in_range"][0]["name"] == "Precision Safety Day"
        assert any("Saturday" in d for d in elig_zero["weekly_offs_in_range"])
        assert elig_zero["manager_on_leave"] is True
        assert elig_zero["team_overlap_count"] >= 1
        assert any("balance" in v.lower() or "insufficient" in v.lower() for v in elig_zero["violations"])

        # 2. Eligible SICK leave on non-holiday, non-overlapping Thursday -> eligible=True with pending_reserved_days=1.0
        clean_thursday = monday + timedelta(days=10)
        r_elig_ok = await client.post(
            "/api/v1/ai/leave-assistant/eligibility",
            json={
                "leave_type": "SICK",
                "start_date": clean_thursday.isoformat(),
                "end_date": clean_thursday.isoformat(),
            },
            headers=_auth_headers(emp1_user),
        )
        assert r_elig_ok.status_code == 200
        elig_ok = r_elig_ok.json()["data"]
        assert elig_ok["eligible"] is True
        assert elig_ok["available_balance"] == 3.0
        assert elig_ok["pending_reserved_days"] == 1.0
        assert elig_ok["remaining_after_request"] == 2.0

        # 3. Conflicts & real Shift / Department breakdown for HR Admin
        r_conf = await client.get("/api/v1/ai/leave/conflicts", headers=_auth_headers(hr_user))
        assert r_conf.status_code == 200
        conf_data = r_conf.json()["data"]
        assert conf_data["total_conflicts"] >= 1
        conflict_types = {item["conflict_type"] for item in conf_data["items"]}
        assert "SAME_TEAM_OVERLAP" in conflict_types or "MANAGER_UNAVAILABLE" in conflict_types

        r_avail = await client.get("/api/v1/ai/leave/team-availability", headers=_auth_headers(hr_user))
        assert r_avail.status_code == 200
        avail = r_avail.json()["data"]
        dept_names = {d["department"] for d in avail["department_breakdown"]}
        shift_names = {s["shift"] for s in avail["shift_breakdown"]}
        assert "Robotics" in dept_names
        assert "Robotics Day Shift" in shift_names
        assert "Morning Shift (9 AM - 6 PM)" not in shift_names


async def test_ai_chat_analyze_persistence_guardrails_and_503_failure(pg_ctx, monkeypatch) -> None:
    """Verify real AI chat persistence, analyze guardrail, 503 failure behavior, 422 forecast validation, and core smoke compat."""
    session, sf = pg_ctx
    co = await _make_company(session, "Quantum AI Labs")
    hr_user = await _make_user(session, company_id=co.id, role=UserRole.HR_ADMIN, name="HR Quantum")
    emp_user = await _make_user(session, company_id=co.id, role=UserRole.EMPLOYEE, name="Emp Quantum")
    emp = await _make_employee(
        session, company_id=co.id, user=emp_user, emp_code="Q-01", first_name="Mira", last_name="Scientist", department="R&D"
    )
    session.add(
        LeavePolicy(id=uuid.uuid4(), company_id=co.id, name="R&D Annual Leave", leave_type="EARNED", days_allowed=20, status="ACTIVE")
    )
    session.add(
        EmployeeLeavePolicy(employee_id=emp.id, leave_type="EARNED", total_days=5, used_days=4)  # only 1.0 remaining!
    )
    session.add(
        HolidayCalendar(
            id=uuid.uuid4(),
            company_id=co.id,
            holiday_name="Quantum Symposium",
            holiday_date=date.today() + timedelta(days=14),
            holiday_type="COMPANY",
        )
    )
    lr = LeaveRequest(
        id=uuid.uuid4(),
        employee_id=emp.id,
        leave_type="EARNED",
        start_date=_next_monday(),
        end_date=_next_monday() + timedelta(days=2),
        total_days=Decimal("3.0"),  # exceeds remaining 1.0!
        reason="Long weekend trip",
        status="PENDING",
    )
    session.add(lr)
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        # 1. Working LLM client -> chat persists to ai_interactions and history returns it
        monkeypatch.setattr(
            "app.services.ai_leave_service.get_llm_client",
            lambda: _StubLLMClient(
                chat_resp="Based on your R&D Annual Leave balance, you have 1.0 EARNED days remaining.",
                complete_resp='{"recommendation": "RECOMMEND_APPROVAL", "confidence_score": 88, "reason": "Request looks fine."}',
            ),
        )
        r_chat = await client.post(
            "/api/v1/ai/leave-assistant/chat",
            json={"query": "How many earned leave days do I have left?"},
            headers=_auth_headers(emp_user),
        )
        assert r_chat.status_code == 200
        chat_data = r_chat.json()["data"]
        assert "1.0 EARNED" in chat_data["answer"]
        assert chat_data["grounded_policies_count"] == 1
        assert chat_data["grounded_holidays_count"] == 1

        r_hist = await client.get("/api/v1/ai/leave-assistant/history", headers=_auth_headers(emp_user))
        assert r_hist.status_code == 200
        hist = r_hist.json()["data"]
        assert hist["total"] == 1
        assert hist["items"][0]["prompt"] == "How many earned leave days do I have left?"

        # Verify DB row exists in ai_interactions
        async with sf() as verify_sess:
            rows = (
                await verify_sess.execute(
                    select(AIInteraction).where(
                        AIInteraction.company_id == co.id,
                        AIInteraction.user_id == emp_user.id,
                        AIInteraction.module == "leave_assistant",
                    )
                )
            ).scalars().all()
            assert len(rows) == 1

        # 2. Deterministic policy guardrail overrides an unsafe AI recommendation.
        r_analyze = await client.post(
            "/api/v1/ai/leave/analyze",
            json={"leave_request_id": str(lr.id)},
            headers=_auth_headers(hr_user),
        )
        assert r_analyze.status_code == 200
        assert r_analyze.json()["data"]["recommendation"] == "MANUAL_REVIEW_REQUIRED"
        assert r_analyze.json()["data"]["analysis_source"] == "DETERMINISTIC_ONLY"
        assert r_analyze.json()["data"]["confidence_score"] is None

        # 3. Failing / offline LLM returns explicit unavailability, never fake approval.
        monkeypatch.setattr(
            "app.services.ai_leave_service.get_llm_client",
            lambda: _StubLLMClient(raise_exc=LLMUnavailableError(reason="Ollama offline", provider="ollama")),
        )
        r_chat_503 = await client.post(
            "/api/v1/ai/leave-assistant/chat",
            json={"query": "Can I carry forward my leave?"},
            headers=_auth_headers(emp_user),
        )
        assert r_chat_503.status_code == 503

        r_analyze_503 = await client.post(
            "/api/v1/ai/leave/analyze",
            json={"leave_request_id": str(lr.id)},
            headers=_auth_headers(hr_user),
        )
        assert r_analyze_503.status_code == 200
        assert r_analyze_503.json()["data"]["recommendation"] == "ANALYSIS_UNAVAILABLE"
        assert r_analyze_503.json()["data"]["analysis_source"] == "UNAVAILABLE"
        assert r_analyze_503.json()["data"]["confidence_score"] is None

        monkeypatch.setattr(
            "app.services.ai_leave_service.get_llm_client",
            lambda: _StubLLMClient(complete_resp='{"recommendation":"APPROVE","confidence_score":95,"reason":"unsafe"}'),
        )
        invalid_ai = await client.post(
            "/api/v1/ai/leave/analyze", json={"leave_request_id": str(lr.id)},
            headers=_auth_headers(hr_user),
        )
        assert invalid_ai.status_code == 200
        assert invalid_ai.json()["data"]["recommendation"] == "ANALYSIS_UNAVAILABLE"

        # Empty LLM string -> also clean 503 (not fake success)
        monkeypatch.setattr(
            "app.services.ai_leave_service.get_llm_client",
            lambda: _StubLLMClient(chat_resp="", complete_resp=""),
        )
        assert (
            await client.post(
                "/api/v1/ai/leave-assistant/chat",
                json={"query": "Explain holidays"},
                headers=_auth_headers(emp_user),
            )
        ).status_code == 503

        # 4. AI Hub forecast invalid date validation -> 422
        r_bad_forecast = await client.post(
            "/api/v1/ai-hub/leave-assistant/forecast",
            json={"startDate": "2026-12-20", "endDate": "2026-12-10"},
            headers=_auth_headers(hr_user),
        )
        assert r_bad_forecast.status_code == 422

        # 5. Core /api/v1/leave-assistant/ & /query grounded without fake 2026 Indian holiday fallback
        core_stub = _StubLLMClient(chat_resp="Your next holiday is Quantum Symposium and you have 1.0 EARNED days left.")
        monkeypatch.setattr("app.services.ai.llm_service.get_llm_client", lambda: core_stub)

        r_core_status = await client.get("/api/v1/leave-assistant/", headers=_auth_headers(emp_user))
        assert r_core_status.status_code == 200
        assert r_core_status.json()["data"]["status"] == "ONLINE"

        r_core_query = await client.post(
            "/api/v1/leave-assistant/query",
            json={"text": "What are upcoming holidays and my leave balance?"},
            headers=_auth_headers(emp_user),
        )
        assert r_core_query.status_code == 200
        core_resp = r_core_query.json()["data"]["response"]
        assert "Quantum Symposium" in core_resp
        system_prompt_sent = core_stub.last_chat_messages[0]["content"]
        assert "Quantum Symposium" in system_prompt_sent
        assert "Independence Day" not in system_prompt_sent

        from app.agents.leave_agent import LeaveAgent

        async with sf() as agent_sess:
            agent = LeaveAgent(agent_sess)
            co_hols = await agent.get_upcoming_holidays(co.id)
            assert [h["name"] for h in co_hols] == ["Quantum Symposium"]
            assert await agent.get_upcoming_holidays(None) == []


async def test_forecast_trends_and_fractional_capacity_from_postgres(pg_ctx) -> None:
    session, _ = pg_ctx
    co = await _make_company(session, "Capacity Lab")
    hr = await _make_user(session, company_id=co.id, role=UserRole.HR_ADMIN, name="Capacity HR")
    employees = []
    for idx in range(3):
        user = await _make_user(session, company_id=co.id, role=UserRole.EMPLOYEE, name=f"Capacity {idx}")
        employees.append(await _make_employee(
            session, company_id=co.id, user=user, emp_code=f"CAP-{idx}",
            first_name=f"Cap{idx}", last_name="Tester", department="Operations",
        ))
    session.add(CompanySettings(
        id=uuid.uuid4(), company_id=co.id,
        working_days=["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
    ))
    today = date.today()
    session.add_all([
        LeaveRequest(id=uuid.uuid4(), employee_id=employees[0].id, leave_type="SICK",
                     start_date=today, end_date=today, total_days=Decimal("1.0"),
                     reason="Current illness", status="APPROVED"),
        LeaveRequest(id=uuid.uuid4(), employee_id=employees[1].id, leave_type="CASUAL",
                     start_date=today, end_date=today, total_days=Decimal("0.5"),
                     duration_type="FIRST_HALF", reason="Morning appointment", status="APPROVED"),
        LeaveRequest(id=uuid.uuid4(), employee_id=employees[2].id, leave_type="CASUAL",
                     start_date=today, end_date=today, total_days=Decimal("1.0"),
                     reason="Pending appointment", status="PENDING"),
    ])
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        headers = _auth_headers(hr)
        availability = (await client.get("/api/v1/ai/leave/team-availability", headers=headers)).json()["data"]
        assert availability["scheduled_capacity"] == 3.0
        assert availability["available_capacity"] == 1.5
        assert availability["availability_percentage"] == 50.0
        assert availability["projected_availability_percentage"] == pytest.approx(16.7, abs=0.1)
        assert availability["approved_full_day_leave"] == 1
        assert availability["approved_half_day_leave"] == 1
        assert availability["pending_leave"] == 1

        forecast = (await client.get(
            "/api/v1/ai/leave/forecast", headers=headers,
            params={"group_by": "daily", "days_ahead": 1},
        )).json()["data"]
        assert forecast["status"] == "OBSERVED_ONLY"
        assert forecast["data"][0]["confirmed_employee_absences"] == 2
        assert forecast["data"][0]["pending_requests"] == 1
        assert forecast["data"][0]["predicted_additional_absences"] is None
        assert forecast["data"][0]["expected_leave_days"] == 1.5

        trends = (await client.get(
            "/api/v1/ai/leave/trends", headers=headers,
            params={"start_date": today.isoformat(), "end_date": today.isoformat(),
                    "group_by": "daily", "leave_status": "APPROVED"},
        )).json()["data"]
        assert trends["data"][0]["leave_count"] == 2
        assert trends["data"][0]["days_sum"] == 1.5
        filtered = (await client.get(
            "/api/v1/ai/leave/trends", headers=headers,
            params={"start_date": today.isoformat(), "end_date": today.isoformat(),
                    "employee_id": str(employees[2].id), "leave_status": "APPROVED"},
        )).json()["data"]
        assert filtered["data"] == []
