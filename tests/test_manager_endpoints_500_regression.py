"""Isolated PostgreSQL 18 regression tests for Manager 500 fixes on 3 endpoints.

Covers:
1. GET /api/v1/performance/goals?start_date=...&end_date=...
2. GET /api/v1/employees/me (and /me/kpis)
3. GET /api/v1/attendance/shifts/me/schedule (and /rosters/my)
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import tempfile
import uuid
from datetime import date, time
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.security import create_access_token, hash_password
from app.db.base import Base, tenant_id_ctx
from app.db.database import get_db_session
from app.main import app as fastapi_app
import app.models  # noqa: F401
from app.models.company import Company
from app.models.department import Department
from app.models.employee import Employee
from app.models.manager import Manager
from app.models.performance import EmployeePerformanceGoal
from app.models.shift import Shift
from app.models.shift_plan import (
    EntryApprovalStatus,
    ShiftPlan,
    ShiftPlanEntry,
    ShiftPlanSource,
    ShiftPlanStatus,
    ShiftType,
)
from app.models.user import OFFICIAL_SUPER_ADMIN_EMAIL, User, UserAccountStatus, UserRole

pytestmark = pytest.mark.asyncio

PG_BIN = Path(r"C:\Program Files\PostgreSQL\18\bin")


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
    """Boot a temporary private PG18 cluster so tests never mutate equnixsphere_prod."""
    if not (PG_BIN / "initdb.exe").exists():
        pytest.skip("PostgreSQL 18 binaries not available for isolated PG test cluster")

    port = _free_port()
    tmp_dir = Path(tempfile.mkdtemp(prefix="pg_mgr_500_fix_"))
    pgdata = tmp_dir / "pgdata"
    logfile = tmp_dir / "pg.log"
    db_name = "ofc360_mgr_regression"

    subprocess.run(
        [str(PG_BIN / "initdb.exe"), "-D", str(pgdata), "-U", "postgres", "-A", "trust", "--encoding=UTF8"],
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
async def pg_session(pg_cluster_info):
    eng = create_async_engine(pg_cluster_info["url"], poolclass=NullPool)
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
            yield s
    finally:
        fastapi_app.dependency_overrides.pop(get_db_session, None)
        tenant_id_ctx.set(None)
        await eng.dispose()


def _auth_headers(user: User) -> dict[str, str]:
    token = create_access_token(
        subject=str(user.id),
        claims={
            "role": user.role.value if hasattr(user.role, "value") else str(user.role),
            "company_id": str(user.company_id) if user.company_id else None,
            "type": "access",
            "email": user.email,
        },
    )
    return {"Authorization": f"Bearer {token}"}


def _unique_phone() -> str:
    return f"9{uuid.uuid4().int % 10**9:09d}"


async def test_manager_with_employee_profile_three_endpoints(pg_session: AsyncSession):
    """Manager with linked Employee profile gets 200 on all 3 endpoints with proper filtering & parsing."""
    company_a = Company(id=uuid.uuid4(), name=f"Alpha Corp {uuid.uuid4().hex[:6]}", status="ACTIVE")
    company_b = Company(id=uuid.uuid4(), name=f"Beta Corp {uuid.uuid4().hex[:6]}", status="ACTIVE")
    pg_session.add_all([company_a, company_b])
    await pg_session.flush()

    mgr_user = User(
        id=uuid.uuid4(),
        company_id=company_a.id,
        name="Manager Alpha",
        email=f"mgr_{uuid.uuid4().hex[:8]}@example.com",
        phone=_unique_phone(),
        password_hash=hash_password("Password@123"),
        role=UserRole.MANAGER,
        account_status=UserAccountStatus.ACTIVE.value,
        is_active=True,
        is_verified=True,
    )
    other_user = User(
        id=uuid.uuid4(),
        company_id=company_b.id,
        name="Manager Beta",
        email=f"mgr_b_{uuid.uuid4().hex[:8]}@example.com",
        phone=_unique_phone(),
        password_hash=hash_password("Password@123"),
        role=UserRole.MANAGER,
        account_status=UserAccountStatus.ACTIVE.value,
        is_active=True,
        is_verified=True,
    )
    pg_session.add_all([mgr_user, other_user])
    await pg_session.flush()

    mgr_emp = Employee(
        id=uuid.uuid4(),
        user_id=mgr_user.id,
        company_id=company_a.id,
        employee_id=f"EMP-{uuid.uuid4().hex[:6]}",
        first_name="Manager",
        last_name="Alpha",
        personal_email=mgr_user.email,
        company_email=mgr_user.email,
        phone=_unique_phone(),
        department="Engineering",
        designation="Engineering Manager",
        joining_date=date(2025, 1, 1),
        role="manager",
        status="ACTIVE",
        employment_status="ACTIVE",
        is_active=True,
    )
    report_emp = Employee(
        id=uuid.uuid4(),
        company_id=company_a.id,
        employee_id=f"EMP-{uuid.uuid4().hex[:6]}",
        first_name="Direct",
        last_name="Report",
        personal_email=f"report_{uuid.uuid4().hex[:8]}@example.com",
        phone=_unique_phone(),
        department="Engineering",
        designation="Developer",
        joining_date=date(2025, 2, 1),
        reporting_manager_id=mgr_emp.id,
        role="employee",
        status="ACTIVE",
        employment_status="ACTIVE",
        is_active=True,
    )
    unrelated_emp_a = Employee(
        id=uuid.uuid4(),
        company_id=company_a.id,
        employee_id=f"EMP-{uuid.uuid4().hex[:6]}",
        first_name="Other",
        last_name="Team",
        personal_email=f"other_a_{uuid.uuid4().hex[:8]}@example.com",
        phone=_unique_phone(),
        department="Sales",
        designation="Executive",
        joining_date=date(2025, 3, 1),
        role="employee",
        status="ACTIVE",
        employment_status="ACTIVE",
        is_active=True,
    )
    emp_b = Employee(
        id=uuid.uuid4(),
        user_id=other_user.id,
        company_id=company_b.id,
        employee_id=f"EMP-{uuid.uuid4().hex[:6]}",
        first_name="Beta",
        last_name="User",
        personal_email=other_user.email,
        phone=_unique_phone(),
        department="Ops",
        designation="Manager",
        joining_date=date(2025, 4, 1),
        role="manager",
        status="ACTIVE",
        employment_status="ACTIVE",
        is_active=True,
    )
    pg_session.add_all([mgr_emp, report_emp, unrelated_emp_a, emp_b])
    await pg_session.flush()

    # Goals: descriptive string values ('100% automated', '50% done'), out-of-range, non-team, and cross-tenant
    goal_team_in_range = EmployeePerformanceGoal(
        id=uuid.uuid4(),
        employee_id=report_emp.id,
        title="Automate CI checks",
        description="Cover core modules",
        target_value="100% automated",
        current_value="50% done",
        due_date=date(2026, 11, 30),
        status="IN_PROGRESS",
    )
    goal_own_in_range = EmployeePerformanceGoal(
        id=uuid.uuid4(),
        employee_id=mgr_emp.id,
        title="Own Leadership OKR",
        target_value="500000 Revenue",
        current_value="250000",
        due_date=date(2026, 11, 30),
        status="ACHIEVED",
    )
    goal_out_of_range = EmployeePerformanceGoal(
        id=uuid.uuid4(),
        employee_id=mgr_emp.id,
        title="Next Month OKR",
        target_value="100",
        current_value="0",
        due_date=date(2026, 12, 15),
        status="PENDING",
    )
    goal_unrelated_a = EmployeePerformanceGoal(
        id=uuid.uuid4(),
        employee_id=unrelated_emp_a.id,
        title="Sales Quota",
        target_value="100% automated",
        current_value="10",
        due_date=date(2026, 11, 30),
        status="IN_PROGRESS",
    )
    goal_company_b = EmployeePerformanceGoal(
        id=uuid.uuid4(),
        employee_id=emp_b.id,
        title="Beta Company Goal",
        target_value="100% automated",
        current_value="10",
        due_date=date(2026, 11, 30),
        status="IN_PROGRESS",
    )
    pg_session.add_all([goal_team_in_range, goal_own_in_range, goal_out_of_range, goal_unrelated_a, goal_company_b])

    # Shift plan + entry for manager employee
    shift = Shift(
        id=uuid.uuid4(),
        company_id=company_a.id,
        name="Day Shift",
        code="DAY_SHIFT",
        start_time=time(9, 0),
        end_time=time(18, 0),
        is_overnight=False,
        duration_minutes=540,
        work_hours=8.0,
        is_active=True,
    )
    plan = ShiftPlan(
        id=uuid.uuid4(),
        company_id=company_a.id,
        plan_type="MONTHLY",
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        status=ShiftPlanStatus.PUBLISHED,
        source=ShiftPlanSource.MANUAL,
    )
    pg_session.add_all([shift, plan])
    await pg_session.flush()

    entry = ShiftPlanEntry(
        id=uuid.uuid4(),
        plan_id=plan.id,
        company_id=company_a.id,
        employee_id=mgr_emp.id,
        shift_date=date(2026, 11, 30),
        shift_type=ShiftType.DAY,
        shift_id=shift.id,
        start_time=time(9, 0),
        end_time=time(18, 0),
        approval_status=EntryApprovalStatus.APPROVED,
    )
    pg_session.add(entry)
    await pg_session.commit()

    headers = _auth_headers(mgr_user)
    transport = ASGITransport(app=fastapi_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Performance goals with date filter & descriptive string values
        r_goals = await client.get(
            "/api/v1/performance/goals?start_date=2026-11-30&end_date=2026-11-30",
            headers=headers,
        )
        assert r_goals.status_code == 200, r_goals.text
        goals_data = r_goals.json()["data"]
        returned_titles = {item["title"] for item in goals_data["items"]}
        assert returned_titles == {"Automate CI checks", "Own Leadership OKR"}
        by_title = {item["title"]: item for item in goals_data["items"]}
        assert by_title["Automate CI checks"]["target_value"] == 100.0
        assert by_title["Automate CI checks"]["current_value"] == 50.0
        assert by_title["Own Leadership OKR"]["target_value"] == 500000.0

        # 2. Employees /me (and /me/kpis)
        r_me = await client.get("/api/v1/employees/me", headers=headers)
        assert r_me.status_code == 200, r_me.text
        me_data = r_me.json()["data"]
        assert me_data["id"] == str(mgr_emp.id)
        assert me_data["user_id"] == str(mgr_user.id)
        assert me_data["role"] == "manager"

        r_kpis = await client.get("/api/v1/employees/me/kpis", headers=headers)
        assert r_kpis.status_code == 200, r_kpis.text
        assert r_kpis.json()["data"]["total_goals"] == 2
        assert r_kpis.json()["data"]["achieved_goals"] == 1

        # 3. Attendance shifts /me/schedule (populated + empty range)
        r_sched = await client.get(
            "/api/v1/attendance/shifts/me/schedule?start_date=2026-11-30&end_date=2026-11-30",
            headers=headers,
        )
        assert r_sched.status_code == 200, r_sched.text
        sched_data = r_sched.json()["data"]
        assert sched_data["employee_id"] == str(mgr_emp.id)
        assert len(sched_data["schedule"]) == 1
        assert sched_data["schedule"][0]["shift_name"] == "Day Shift"
        assert sched_data["schedule"][0]["start_time"] == "09:00"
        assert sched_data["schedule"][0]["end_time"] == "18:00"
        assert sched_data["schedule"][0]["duration_hours"] == 9.0

        r_sched_empty = await client.get(
            "/api/v1/attendance/shifts/me/schedule?start_date=2026-12-01&end_date=2026-12-07",
            headers=headers,
        )
        assert r_sched_empty.status_code == 200, r_sched_empty.text
        assert r_sched_empty.json()["data"]["schedule"] == []


async def test_manager_without_employee_profile_graceful_responses(pg_session: AsyncSession):
    """Manager without an Employee row never triggers 500: returns 200 for goals and 404 for /employees/me & /shifts/me/schedule."""
    company = Company(id=uuid.uuid4(), name=f"NoEmp Corp {uuid.uuid4().hex[:6]}", status="ACTIVE")
    pg_session.add(company)
    await pg_session.flush()

    mgr_user = User(
        id=uuid.uuid4(),
        company_id=company.id,
        name="Manager Only",
        email=f"mgr_only_{uuid.uuid4().hex[:8]}@example.com",
        phone=_unique_phone(),
        password_hash=hash_password("Password@123"),
        role=UserRole.MANAGER,
        account_status=UserAccountStatus.ACTIVE.value,
        is_active=True,
        is_verified=True,
    )
    pg_session.add(mgr_user)
    await pg_session.flush()

    mgr_row = Manager(
        id=uuid.uuid4(),
        user_id=mgr_user.id,
        company_id=company.id,
        manager_id=f"MGR-{uuid.uuid4().hex[:6]}",
        first_name="Manager",
        last_name="Only",
        personal_email=mgr_user.email,
        phone=_unique_phone(),
        department="Operations",
        designation="Operations Manager",
        joining_date=date(2025, 1, 1),
        role="manager",
        status="ACTIVE",
        employment_status="ACTIVE",
        is_first_login=False,
    )
    pg_session.add(mgr_row)
    await pg_session.commit()

    headers = _auth_headers(mgr_user)
    transport = ASGITransport(app=fastapi_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_goals = await client.get(
            "/api/v1/performance/goals?start_date=2026-11-30&end_date=2026-11-30",
            headers=headers,
        )
        assert r_goals.status_code == 200, r_goals.text
        assert r_goals.json()["data"]["items"] == []
        assert r_goals.json()["data"]["total"] == 0

        r_me = await client.get("/api/v1/employees/me", headers=headers)
        assert r_me.status_code == 404, r_me.text

        r_sched = await client.get("/api/v1/attendance/shifts/me/schedule", headers=headers)
        assert r_sched.status_code == 404, r_sched.text


async def test_manager_shift_schedule_handles_drifted_pg_enum_names(pg_session: AsyncSession):
    """Verify /shifts/me/schedule and /rosters/my work even when PG enum type names use underscores (entry_approval_status, shift_plan_status)."""
    await pg_session.execute(text("""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'entry_approval_status') THEN
                CREATE TYPE entry_approval_status AS ENUM ('APPROVED', 'PENDING', 'REJECTED');
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'shift_plan_status') THEN
                CREATE TYPE shift_plan_status AS ENUM ('DRAFT', 'PUBLISHED', 'ARCHIVED');
            END IF;
        END$$;
    """))
    await pg_session.execute(text(
        "ALTER TABLE shift_plan_entries ALTER COLUMN approval_status TYPE entry_approval_status USING approval_status::text::entry_approval_status"
    ))
    await pg_session.execute(text(
        "ALTER TABLE shift_plans ALTER COLUMN status TYPE shift_plan_status USING status::text::shift_plan_status"
    ))
    await pg_session.execute(text(
        "ALTER TABLE shift_plan_entries ALTER COLUMN shift_type TYPE varchar(30) USING shift_type::text"
    ))
    await pg_session.commit()

    company = Company(id=uuid.uuid4(), name=f"Drift Corp {uuid.uuid4().hex[:6]}", status="ACTIVE")
    pg_session.add(company)
    await pg_session.flush()

    mgr_user = User(
        id=uuid.uuid4(),
        company_id=company.id,
        name="Drift Manager",
        email=f"drift_mgr_{uuid.uuid4().hex[:8]}@example.com",
        phone=_unique_phone(),
        password_hash=hash_password("Password@123"),
        role=UserRole.MANAGER,
        account_status=UserAccountStatus.ACTIVE.value,
        is_active=True,
        is_verified=True,
    )
    pg_session.add(mgr_user)
    await pg_session.flush()

    mgr_emp = Employee(
        id=uuid.uuid4(),
        user_id=mgr_user.id,
        company_id=company.id,
        employee_id=f"EMP-{uuid.uuid4().hex[:6]}",
        first_name="Drift",
        last_name="Manager",
        personal_email=mgr_user.email,
        phone=_unique_phone(),
        department="Ops",
        designation="Manager",
        joining_date=date(2025, 1, 1),
        role="manager",
        status="ACTIVE",
        employment_status="ACTIVE",
        is_active=True,
    )
    shift = Shift(
        id=uuid.uuid4(),
        company_id=company.id,
        name="Morning Shift",
        code="MORNING_SHIFT",
        start_time=time(8, 30),
        end_time=time(17, 30),
        is_overnight=False,
        duration_minutes=540,
        work_hours=8.0,
        is_active=True,
    )
    plan_id = uuid.uuid4()
    pg_session.add_all([mgr_emp, shift])
    await pg_session.flush()

    await pg_session.execute(
        text("""
            INSERT INTO shift_plans (id, company_id, plan_type, period_start, period_end, status, source)
            VALUES (:id, :cid, 'MONTHLY', '2026-11-01', '2026-11-30', 'PUBLISHED'::shift_plan_status, 'MANUAL'::shiftplansource)
        """),
        {"id": plan_id, "cid": company.id},
    )
    await pg_session.execute(
        text("""
            INSERT INTO shift_plan_entries (id, plan_id, company_id, employee_id, shift_date, shift_type, shift_id, start_time, end_time, approval_status)
            VALUES (:id, :pid, :cid, :eid, '2026-11-30', 'DAY', :sid, '08:30', '17:30', 'APPROVED'::entry_approval_status)
        """),
        {"id": uuid.uuid4(), "pid": plan_id, "cid": company.id, "eid": mgr_emp.id, "sid": shift.id},
    )
    await pg_session.commit()

    headers = _auth_headers(mgr_user)
    transport = ASGITransport(app=fastapi_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_sched = await client.get(
            "/api/v1/attendance/shifts/me/schedule?start_date=2026-11-30&end_date=2026-11-30",
            headers=headers,
        )
        assert r_sched.status_code == 200, r_sched.text
        data = r_sched.json()["data"]
        assert len(data["schedule"]) == 1
        assert data["schedule"][0]["shift_name"] == "Morning Shift"
        assert data["schedule"][0]["start_time"] == "08:30"
        assert data["schedule"][0]["end_time"] == "17:30"

        r_roster = await client.get(
            "/api/v1/attendance/rosters/my?month=11&year=2026",
            headers=headers,
        )
        assert r_roster.status_code == 200, r_roster.text
        assert r_roster.json()["data"]["total"] == 1


async def test_manager_without_employee_but_with_team_goals(pg_session: AsyncSession):
    """Manager without an Employee row still sees department team goals on /performance/goals."""
    company = Company(id=uuid.uuid4(), name=f"MgrTeam Corp {uuid.uuid4().hex[:6]}", status="ACTIVE")
    pg_session.add(company)
    await pg_session.flush()

    mgr_user = User(
        id=uuid.uuid4(),
        company_id=company.id,
        name="Manager With Team",
        email=f"mgr_team_{uuid.uuid4().hex[:8]}@example.com",
        phone=_unique_phone(),
        password_hash=hash_password("Password@123"),
        role=UserRole.MANAGER,
        account_status=UserAccountStatus.ACTIVE.value,
        is_active=True,
        is_verified=True,
    )
    emp_user = User(
        id=uuid.uuid4(),
        company_id=company.id,
        name="Team Member",
        email=f"emp_team_{uuid.uuid4().hex[:8]}@example.com",
        phone=_unique_phone(),
        password_hash=hash_password("Password@123"),
        role=UserRole.EMPLOYEE,
        account_status=UserAccountStatus.ACTIVE.value,
        is_active=True,
        is_verified=True,
    )
    pg_session.add_all([mgr_user, emp_user])
    await pg_session.flush()

    dept = Department(
        id=uuid.uuid4(),
        company_id=company.id,
        department_code=f"ENG-{uuid.uuid4().hex[:4].upper()}",
        department_name="Engineering",
        location="HQ",
        manager_id=mgr_user.id,
    )
    mgr_row = Manager(
        id=uuid.uuid4(),
        user_id=mgr_user.id,
        company_id=company.id,
        manager_id=f"MGR-{uuid.uuid4().hex[:6]}",
        first_name="Manager",
        last_name="WithTeam",
        personal_email=mgr_user.email,
        phone=_unique_phone(),
        department="Engineering",
        designation="Manager",
        joining_date=date(2025, 1, 1),
        role="manager",
        status="ACTIVE",
        employment_status="ACTIVE",
        is_first_login=False,
    )
    pg_session.add_all([dept, mgr_row])
    await pg_session.flush()

    report_emp = Employee(
        id=uuid.uuid4(),
        user_id=emp_user.id,
        company_id=company.id,
        employee_id=f"EMP-{uuid.uuid4().hex[:6]}",
        first_name="Team",
        last_name="Member",
        personal_email=emp_user.email,
        phone=_unique_phone(),
        department="Engineering",
        department_id=dept.id,
        designation="Engineer",
        joining_date=date(2025, 2, 1),
        role="employee",
        status="ACTIVE",
        employment_status="ACTIVE",
        is_active=True,
    )
    pg_session.add(report_emp)
    await pg_session.flush()

    pg_session.add(
        EmployeePerformanceGoal(
            id=uuid.uuid4(),
            employee_id=report_emp.id,
            title="Team Deliverable",
            target_value="100% automated",
            current_value="80%",
            due_date=date(2026, 11, 30),
            status="IN_PROGRESS",
        )
    )
    await pg_session.commit()

    transport = ASGITransport(app=fastapi_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_mgr = await client.get(
            "/api/v1/performance/goals?start_date=2026-11-30&end_date=2026-11-30",
            headers=_auth_headers(mgr_user),
        )
        assert r_mgr.status_code == 200, r_mgr.text
        assert r_mgr.json()["data"]["total"] == 1
        assert r_mgr.json()["data"]["items"][0]["title"] == "Team Deliverable"
        assert r_mgr.json()["data"]["items"][0]["target_value"] == 100.0
        assert r_mgr.json()["data"]["items"][0]["current_value"] == 80.0

        r_emp = await client.get(
            "/api/v1/performance/goals?start_date=2026-11-30&end_date=2026-11-30",
            headers=_auth_headers(emp_user),
        )
        assert r_emp.status_code == 200, r_emp.text
        assert r_emp.json()["data"]["total"] == 1


async def test_super_admin_blocked_on_tenant_manager_endpoints(pg_session: AsyncSession):
    """Super Admin remains blocked (403) on tenant operational endpoints."""
    sa_user = User(
        id=uuid.uuid4(),
        company_id=None,
        name="Platform Owner",
        email=OFFICIAL_SUPER_ADMIN_EMAIL,
        phone=_unique_phone(),
        password_hash=hash_password("Password@123"),
        role=UserRole.SUPER_ADMIN,
        account_status=UserAccountStatus.ACTIVE.value,
        is_active=True,
        is_verified=True,
    )
    pg_session.add(sa_user)
    await pg_session.commit()

    headers = _auth_headers(sa_user)
    transport = ASGITransport(app=fastapi_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        for url in (
            "/api/v1/performance/goals?start_date=2026-11-30&end_date=2026-11-30",
            "/api/v1/employees/me",
            "/api/v1/attendance/shifts/me/schedule",
        ):
            resp = await client.get(url, headers=headers)
            assert resp.status_code == 403, f"{url} returned {resp.status_code}: {resp.text}"
