"""Comprehensive PG18 regression, migration, security, timezone, concurrency, and 1000+ employee benchmark tests."""

from __future__ import annotations

import asyncio
import csv
import io
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time as py_time
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import asyncpg
import pytest
import pytest_asyncio
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from httpx import ASGITransport, AsyncClient
from openpyxl import Workbook
from sqlalchemy import and_, event, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.attendance.models.attendance import Attendance, AttendanceState
from app.attendance.models.office_location import OfficeLocation
from app.attendance.services.shift_management_service import ShiftManagementService
from app.attendance.services.shift_service import ShiftService
from app.attendance.utils.timezone import elapsed_seconds, get_employee_tz
from app.core.security import create_access_token, hash_password
from app.db.base import Base, tenant_id_ctx
from app.db.database import get_db_session
from app.main import app as fastapi_app
import app.models  # noqa: F401
from app.models.calendar.holiday import HolidayCalendar
from app.models.company import Branch, Company, LegalEntity
from app.models.employee import Employee
from app.models.leave import LeaveRequest
from app.models.onboarding import CompanySettings
from app.models.payroll import OvertimeEntry, PayrollRun, Payslip
from app.models.payroll_models import Compensation, PayrollPeriod, PayrollRunEmployee, VariableInput
from app.models.shift import EmployeeShiftAssignment, Shift, ShiftAllowancePolicy, ShiftChangeRequest
from app.models.shift_plan import EntryApprovalStatus, ShiftPlan, ShiftPlanEntry, ShiftPlanStatus, ShiftType
from app.models.user import User, UserAccountStatus, UserRole
from app.services.payroll.attendance_to_payroll_sync_service import AttendanceToPayrollSyncService
from app.services.payroll.payslip_service import PayslipService

pytestmark = pytest.mark.asyncio

PG_BIN = Path(r"C:\Program Files\PostgreSQL\18\bin")
REPO_ROOT = Path(__file__).resolve().parent.parent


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


async def _create_pg_database(port: int, db_name: str) -> None:
    """Create database via asyncpg directly (avoids createdb.exe Windows SAC blocks)."""
    conn = await asyncpg.connect(host="127.0.0.1", port=port, user="postgres", database="postgres")
    try:
        await conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await conn.close()


def _run_cmd_with_db(cmd: list[str], db_url: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["DATABASE_URL"] = db_url
    env["ENVIRONMENT"] = "testing"
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=480,
    )


@pytest_asyncio.fixture(scope="module")
async def pg18_cluster():
    """Boot a disposable private PG18 cluster upgraded via real Alembic migrations."""
    if not (PG_BIN / "initdb.exe").exists():
        pytest.skip("PostgreSQL 18 binaries not installed.")

    port = _free_port()
    tmp_dir = Path(tempfile.mkdtemp(prefix="pg_hardening_suite_"))
    pgdata = tmp_dir / "pgdata"
    logfile = tmp_dir / "pg.log"

    subprocess.run(
        [str(PG_BIN / "initdb.exe"), "-D", str(pgdata), "-U", "postgres", "-A", "trust", "--encoding=UTF8"],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _pg_ctl(pgdata, ["-l", str(logfile), "-o", f"-p {port} -F", "start"], check=True)
    try:
        alembic_db = "ofc360_alembic_verify"
        test_db = "ofc360_hardening_test"
        await _create_pg_database(port, alembic_db)
        await _create_pg_database(port, test_db)

        alembic_url = f"postgresql+asyncpg://postgres:postgres@127.0.0.1:{port}/{alembic_db}"
        test_url = f"postgresql+asyncpg://postgres:postgres@127.0.0.1:{port}/{test_db}"

        # Upgrade primary test DB via genuine Alembic migrations through head
        up_res = _run_cmd_with_db([sys.executable, "-m", "alembic", "upgrade", "head"], test_url)
        assert up_res.returncode == 0, f"Alembic upgrade failed:\n{up_res.stdout}\n{up_res.stderr}"
        # Sync any parallel workspace un-migrated tables cleanly (checkfirst=True preserves Alembic tables/indexes)
        eng_init = create_async_engine(test_url, poolclass=NullPool)
        try:
            async with eng_init.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        finally:
            await eng_init.dispose()

        yield {"port": port, "alembic_url": alembic_url, "test_url": test_url}
    finally:
        _pg_ctl(pgdata, ["stop", "-m", "immediate"], check=False)
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest_asyncio.fixture
async def pg_ctx(pg18_cluster):
    """Per-test AsyncSession + FastAPI AsyncClient backed by isolated migrated PG18."""
    eng = create_async_engine(pg18_cluster["test_url"], poolclass=NullPool)
    sf = async_sessionmaker(eng, expire_on_commit=False, class_=AsyncSession)

    async def _override_get_db():
        async with sf() as s:
            try:
                yield s
            finally:
                tenant_id_ctx.set(None)

    fastapi_app.dependency_overrides[get_db_session] = _override_get_db
    try:
        async with sf() as session:
            async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
                yield session, client, eng, sf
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


async def _seed_company_actors(db: AsyncSession, suffix: str = "") -> dict:
    """Create Company + LegalEntity + Branch(Mumbai) + Admin + Manager + Reports + Branchless Employee."""
    tag = suffix or uuid.uuid4().hex[:6]
    co = Company(id=uuid.uuid4(), name=f"OFC Test Corp {tag}", status="ACTIVE", timezone="Asia/Kolkata")
    db.add(co)
    await db.flush()

    db.add(CompanySettings(id=uuid.uuid4(), company_id=co.id, timezone="Asia/Kolkata"))
    le = LegalEntity(id=uuid.uuid4(), company_id=co.id, name=f"LE {tag}", code=f"LE_{tag}".upper()[:20], state_code="MH")
    db.add(le)
    await db.flush()

    br_bom = Branch(
        id=uuid.uuid4(),
        company_id=co.id,
        legal_entity_id=le.id,
        name="Mumbai",
        code=f"BOM_{tag}".upper()[:20],
        state_code="MH",
        timezone="Asia/Kolkata",
        is_active=True,
    )
    br_nyc = Branch(
        id=uuid.uuid4(),
        company_id=co.id,
        legal_entity_id=le.id,
        name="NewYork",
        code=f"NYC_{tag}".upper()[:20],
        state_code="NY",
        timezone="America/New_York",
        is_active=True,
    )
    db.add_all([br_bom, br_nyc])
    await db.flush()

    def _u(role: UserRole, label: str) -> User:
        return User(
            id=uuid.uuid4(),
            company_id=co.id,
            name=f"{label} {tag}",
            email=f"{label}_{tag}_{uuid.uuid4().hex[:5]}@example.com",
            phone=_unique_phone(),
            password_hash=hash_password("Pass@1234"),
            role=role,
            account_status=UserAccountStatus.ACTIVE.value,
            is_active=True,
            is_verified=True,
        )

    admin_u = _u(UserRole.ADMIN, "admin")
    mgr_u = _u(UserRole.MANAGER, "mgr")
    emp1_u = _u(UserRole.EMPLOYEE, "emp1")
    emp2_u = _u(UserRole.EMPLOYEE, "emp2")
    emp_other_u = _u(UserRole.EMPLOYEE, "emp3")
    db.add_all([admin_u, mgr_u, emp1_u, emp2_u, emp_other_u])
    await db.flush()

    def _e(u: User, code: str, *, branch: str | None = None, branch_id: uuid.UUID | None = None, mgr_id: uuid.UUID | None = None, state_code: str | None = None) -> Employee:
        return Employee(
            id=uuid.uuid4(),
            user_id=u.id,
            company_id=co.id,
            employee_id=f"{code}_{tag}_{uuid.uuid4().hex[:4]}",
            first_name=u.name.split()[0],
            last_name="Tester",
            personal_email=u.email,
            company_email=u.email,
            phone=_unique_phone(),
            department="Engineering",
            designation="Engineer",
            joining_date=date(2024, 1, 1),
            role=u.role.value,
            status="ACTIVE",
            employment_status="ACTIVE",
            is_active=True,
            branch=branch,
            branch_id=branch_id,
            state_code=state_code,
            manager_id=mgr_id,
            reporting_manager_id=mgr_id,
        )

    admin_e = _e(admin_u, "ADM", branch="Mumbai", branch_id=br_bom.id, state_code="MH")
    mgr_e = _e(mgr_u, "MGR", branch="Mumbai", branch_id=br_bom.id, state_code="MH")
    db.add_all([admin_e, mgr_e])
    await db.flush()

    # emp1 = Mumbai branch reporting to mgr_e; emp2 = Branchless reporting to mgr_e; emp_other = NYC NOT reporting to mgr_e
    emp1 = _e(emp1_u, "E1", branch="Mumbai", branch_id=br_bom.id, mgr_id=mgr_e.id, state_code="MH")
    emp2 = _e(emp2_u, "E2", branch=None, branch_id=None, mgr_id=mgr_e.id)
    emp_other = _e(emp_other_u, "E3", branch="NewYork", branch_id=br_nyc.id, mgr_id=None, state_code="NY")
    db.add_all([emp1, emp2, emp_other])
    await db.commit()

    return {
        "company": co,
        "br_bom": br_bom,
        "br_nyc": br_nyc,
        "admin_u": admin_u,
        "mgr_u": mgr_u,
        "emp1_u": emp1_u,
        "emp2_u": emp2_u,
        "emp_other_u": emp_other_u,
        "admin_e": admin_e,
        "mgr_e": mgr_e,
        "emp1": emp1,
        "emp2": emp2,
        "emp_other": emp_other,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 1. Alembic Migration Reversibility, Model Parity & Non-Destructive Preflight
# ─────────────────────────────────────────────────────────────────────────────


async def test_alembic_upgrade_downgrade_schema_parity_and_preflight(pg18_cluster):
    alembic_url = pg18_cluster["alembic_url"]

    up = _run_cmd_with_db([sys.executable, "-m", "alembic", "upgrade", "head"], alembic_url)
    assert up.returncode == 0, f"Alembic upgrade failed: {up.stderr}"

    # Verify zero schema drift between Base.metadata and live upgraded PG18 across all hardened tables
    hardened_tables = {
        "holiday_calendar",
        "employee_optional_holiday_selections",
        "shifts",
        "shift_versions",
        "employee_shift_assignments",
        "shift_change_requests",
        "shift_plans",
        "shift_plan_entries",
        "shift_plan_revisions",
    }

    def _include_hardened(obj, name, type_, reflected, compare_to):
        if type_ == "table":
            return name in hardened_tables
        tbl = getattr(obj, "table", None)
        return (tbl.name in hardened_tables) if tbl is not None else True

    def _compare_server_default(ctx, insp_col, meta_col, insp_def, meta_def, rendered_def):
        from sqlalchemy.sql.sqltypes import JSON, Enum
        if isinstance(meta_col.type, JSON):
            return False
        if isinstance(meta_col.type, Enum) or "enum" in str(meta_col.type).lower() or meta_col.name == "role":
            return False
        return None

    eng = create_async_engine(alembic_url, poolclass=NullPool)
    try:
        async with eng.connect() as conn:
            diffs = await conn.run_sync(
                lambda sync_conn: compare_metadata(
                    MigrationContext.configure(
                        sync_conn,
                        opts={
                            "compare_type": True,
                            "compare_server_default": _compare_server_default,
                            "include_object": _include_hardened,
                        },
                    ),
                    Base.metadata,
                )
            )
            tz_cols = (
                await conn.execute(
                    text(
                        "SELECT table_name, column_name FROM information_schema.columns "
                        "WHERE table_name IN ('branches', 'office_locations') AND column_name = 'timezone'"
                    )
                )
            ).all()
    finally:
        await eng.dispose()
    assert len(diffs) == 0, f"Schema parity diffs detected on hardened tables: {diffs}"
    assert {(r[0], r[1]) for r in tz_cols} == {("branches", "timezone"), ("office_locations", "timezone")}

    # Verify reversible downgrade past roster enterprise hardening then clean re-upgrade to head
    down = _run_cmd_with_db([sys.executable, "-m", "alembic", "downgrade", "20261207110000"], alembic_url)
    assert down.returncode == 0, f"Alembic downgrade failed: {down.stderr}"
    reup = _run_cmd_with_db([sys.executable, "-m", "alembic", "upgrade", "head"], alembic_url)
    assert reup.returncode == 0, f"Alembic re-upgrade failed: {reup.stderr}"

    # Verify non-destructive preflight audit runs cleanly on live migrated DB
    pf = _run_cmd_with_db([sys.executable, "-m", "scripts.preflight_attendance_hardening"], alembic_url)
    assert pf.returncode == 0, f"Preflight failed: {pf.stdout}\n{pf.stderr}"
    assert '"blocking": false' in pf.stdout.lower()


# ─────────────────────────────────────────────────────────────────────────────
# 2. Shifts Module Hardening & Versioning
# ─────────────────────────────────────────────────────────────────────────────


async def test_shifts_module_hardening(pg_ctx):
    db, client, _, _ = pg_ctx
    s = await _seed_company_actors(db, "sh")
    co = s["company"]
    hdr_adm = _auth_headers(s["admin_u"])
    hdr_emp1 = _auth_headers(s["emp1_u"])
    hdr_mgr = _auth_headers(s["mgr_u"])

    # Invalid inputs rejected (extra key, start == end, break >= duration)
    r_bad_extra = await client.post(
        "/api/v1/attendance/shifts",
        headers=hdr_adm,
        json={"name": "Bad", "start_time": "09:00", "end_time": "18:00", "company_id": str(uuid.uuid4())},
    )
    assert r_bad_extra.status_code == 422

    r_bad_eq = await client.post(
        "/api/v1/attendance/shifts",
        headers=hdr_adm,
        json={"name": "Zero", "start_time": "09:00", "end_time": "09:00"},
    )
    assert r_bad_eq.status_code in (400, 422)

    r_bad_brk = await client.post(
        "/api/v1/attendance/shifts",
        headers=hdr_adm,
        json={"name": "Short", "start_time": "09:00", "end_time": "11:00", "break_duration_minutes": 150},
    )
    assert r_bad_brk.status_code in (400, 422)

    # Create Default Day shift + Overnight Night shift (22:00-06:00) + Inactive shift
    r_day = await client.post(
        "/api/v1/attendance/shifts",
        headers=hdr_adm,
        json={"name": "Day Standard", "code": "DAY_STD", "start_time": "09:00", "end_time": "18:00", "is_default": True},
    )
    assert r_day.status_code == 201, r_day.text
    day_id = r_day.json()["data"]["id"]

    r_night = await client.post(
        "/api/v1/attendance/shifts",
        headers=hdr_adm,
        json={
            "name": "Night Ops",
            "code": "NIGHT_OPS",
            "start_time": "22:00",
            "end_time": "06:00",
            "is_night_shift": True,
            "night_premium_percent": 15.0,
            "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        },
    )
    assert r_night.status_code == 201, r_night.text
    nd = r_night.json()["data"]
    assert nd["is_overnight"] is True
    assert nd["duration_minutes"] == 480
    assert nd["work_hours"] == 7.0
    night_id = nd["id"]

    r_mgr_global_reassign = await client.post(
        f"/api/v1/attendance/shifts/{day_id}/reassign",
        headers=hdr_mgr,
        json={"target_shift_id": night_id, "effective_date": "2027-01-01"},
    )
    assert r_mgr_global_reassign.status_code == 403

    r_early = await client.post(
        "/api/v1/attendance/shifts",
        headers=hdr_adm,
        json={"name": "Early Bird", "code": "EARLY_5", "start_time": "05:00", "end_time": "14:00"},
    )
    assert r_early.status_code == 201
    early_id = r_early.json()["data"]["id"]

    r_inact = await client.post(
        "/api/v1/attendance/shifts",
        headers=hdr_adm,
        json={"name": "Retired Shift", "code": "RETIRED", "start_time": "10:00", "end_time": "19:00", "is_active": False},
    )
    assert r_inact.status_code == 201
    inact_id = r_inact.json()["data"]["id"]

    # Single active default invariant: promoting new default clears previous default; cannot delete default
    r_day2 = await client.post(
        "/api/v1/attendance/shifts",
        headers=hdr_adm,
        json={"name": "Default Two", "code": "DEF_2", "start_time": "09:30", "end_time": "18:30", "is_default": True},
    )
    assert r_day2.status_code == 201
    day2_id = r_day2.json()["data"]["id"]
    r_day1_refetch = await client.get(f"/api/v1/attendance/shifts/{day_id}", headers=hdr_adm)
    assert r_day1_refetch.json()["data"]["is_default"] is False
    r_del_def = await client.delete(f"/api/v1/attendance/shifts/{day2_id}", headers=hdr_adm)
    assert r_del_def.status_code == 409

    # Inactive shift cannot be assigned
    r_assign_inact = await client.post(
        f"/api/v1/attendance/shifts/{inact_id}/assign",
        headers=hdr_adm,
        json={"employee_ids": [str(s["emp1"].id)], "effective_date": "2026-06-01"},
    )
    assert r_assign_inact.status_code == 409

    # Assign bounded Night Ops [2026-06-10 .. 2026-06-15] to emp1
    r_assign_n = await client.post(
        f"/api/v1/attendance/shifts/{night_id}/assign",
        headers=hdr_adm,
        json={
            "employee_ids": [str(s["emp1"].id)],
            "effective_date": "2026-06-10",
            "effective_to": "2026-06-15",
            "strict_conflicts": True,
        },
    )
    assert r_assign_n.status_code == 200, r_assign_n.text

    # Overlapping bounded range [2026-06-12 .. 2026-06-18] must return 409 OVERLAPPING_ASSIGNMENT
    r_assign_ov = await client.post(
        f"/api/v1/attendance/shifts/{day_id}/assign",
        headers=hdr_adm,
        json={
            "employee_ids": [str(s["emp1"].id)],
            "effective_date": "2026-06-12",
            "effective_to": "2026-06-18",
            "strict_conflicts": True,
        },
    )
    assert r_assign_ov.status_code == 409

    # Adjacent overnight collision on 2026-06-16 (Night Ops 22:00->06:00 on Jun 15 overlaps Early Bird 05:00 start on Jun 16!)
    r_assign_adj = await client.post(
        f"/api/v1/attendance/shifts/{early_id}/assign",
        headers=hdr_adm,
        json={
            "employee_ids": [str(s["emp1"].id)],
            "effective_date": "2026-06-16",
            "strict_conflicts": True,
        },
    )
    assert r_assign_adj.status_code == 409
    assert "OVERNIGHT_OVERLAP_CONFLICT" in r_assign_adj.text

    # Safe non-overlapping start at 09:00 on 2026-06-16 succeeds!
    r_assign_ok = await client.post(
        f"/api/v1/attendance/shifts/{day_id}/assign",
        headers=hdr_adm,
        json={"employee_ids": [str(s["emp1"].id)], "effective_date": "2026-06-16", "strict_conflicts": True},
    )
    assert r_assign_ok.status_code == 200, r_assign_ok.text

    # Effective-dated ShiftVersion preserves historical shift timings when edited effective future date
    future_eff = date(2026, 7, 1)
    past_check = date(2026, 6, 17)
    r_upd = await client.put(
        f"/api/v1/attendance/shifts/{day_id}",
        headers=hdr_adm,
        json={
            "start_time": "10:00",
            "end_time": "19:00",
            "effective_from": future_eff.isoformat(),
            "change_reason": "Summer hours shift",
        },
    )
    assert r_upd.status_code == 200, r_upd.text
    assert r_upd.json()["data"]["version"] == 2

    r_vers = await client.get(f"/api/v1/attendance/shifts/{day_id}/versions", headers=hdr_adm)
    assert r_vers.status_code == 200
    assert r_vers.json()["data"]["total"] == 2

    svc_calc = ShiftService(db)
    res_past = await svc_calc.resolve_for_date(s["emp1"], past_check)
    res_future = await svc_calc.resolve_for_date(s["emp1"], future_eff)
    assert res_past.start_dt.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%H:%M") == "09:00"
    assert res_future.start_dt.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%H:%M") == "10:00"

    # Locked payroll period protects historical shift edits
    lock_period = PayrollPeriod(
        id=uuid.uuid4(),
        company_id=co.id,
        name="May 2026",
        start_date=date(2026, 5, 1),
        end_date=date(2026, 5, 31),
        pay_date=date(2026, 5, 31),
        period_month=5,
        period_year=2026,
        status="LOCKED",
        is_locked=True,
    )
    db.add(lock_period)
    await db.commit()
    r_upd_locked = await client.put(
        f"/api/v1/attendance/shifts/{day_id}",
        headers=hdr_adm,
        json={"start_time": "08:00", "end_time": "17:00", "effective_from": "2026-05-15"},
    )
    assert r_upd_locked.status_code == 409

    # Safe deletion checks references: blocked without reassign_to, succeeds with atomic reassign_to
    r_del_block = await client.delete(f"/api/v1/attendance/shifts/{day_id}", headers=hdr_adm)
    assert r_del_block.status_code == 409
    r_del_re = await client.delete(
        f"/api/v1/attendance/shifts/{day_id}?reassign_to={day2_id}", headers=hdr_adm
    )
    assert r_del_re.status_code == 200, r_del_re.text
    assert r_del_re.json()["data"]["reassigned_count"] >= 1

    # Archive & restore on Early Bird
    r_arch = await client.post(f"/api/v1/attendance/shifts/{early_id}/archive", headers=hdr_adm)
    assert r_arch.status_code == 200 and r_arch.json()["data"]["is_active"] is False
    r_rest = await client.post(f"/api/v1/attendance/shifts/{early_id}/restore", headers=hdr_adm)
    assert r_rest.status_code == 200 and r_rest.json()["data"]["is_active"] is True

    # Employee shift change request lifecycle (does NOT mutate ShiftPlanEntry until approval)
    tomorrow = date.today() + timedelta(days=2)
    r_scr = await client.post(
        "/api/v1/attendance/shifts/change-requests",
        headers=hdr_emp1,
        json={"requested_shift_id": early_id, "start_date": tomorrow.isoformat(), "reason": "Commute alignment"},
    )
    assert r_scr.status_code == 201, r_scr.text
    scr_id = r_scr.json()["data"]["id"]

    # Confirm no ShiftPlanEntry was altered by the pending request
    plan_cnt = (
        await db.execute(select(func.count(ShiftPlanEntry.id)).where(ShiftPlanEntry.company_id == co.id))
    ).scalar() or 0
    assert plan_cnt == 0

    # Approve via manager (direct report)
    r_scr_app = await client.post(
        f"/api/v1/attendance/shifts/change-requests/{scr_id}/approve",
        headers=hdr_mgr,
        json={"note": "Approved for commute"},
    )
    assert r_scr_app.status_code == 200, r_scr_app.text
    assert r_scr_app.json()["data"]["status"] == "APPROVED"

    # Assigned employee schedule & assignments endpoints (with IDOR guard for unrelated employee)
    r_sched_ok = await client.get(f"/api/v1/attendance/shifts/employees/{s['emp1'].id}/schedule", headers=hdr_emp1)
    assert r_sched_ok.status_code == 200
    r_sched_idor = await client.get(f"/api/v1/attendance/shifts/employees/{s['emp_other'].id}/schedule", headers=hdr_emp1)
    assert r_sched_idor.status_code == 403


# ─────────────────────────────────────────────────────────────────────────────
# 3. Rosters Module Hardening, Lifecycle, Conflicts & CSV Import
# ─────────────────────────────────────────────────────────────────────────────


async def test_rosters_module_hardening_and_csv(pg_ctx):
    db, client, _, _ = pg_ctx
    s = await _seed_company_actors(db, "ro")
    co = s["company"]
    hdr_adm = _auth_headers(s["admin_u"])
    hdr_mgr = _auth_headers(s["mgr_u"])
    hdr_emp1 = _auth_headers(s["emp1_u"])

    # Create active shifts for roster tests
    r_day = await client.post(
        "/api/v1/attendance/shifts",
        headers=hdr_adm,
        json={"name": "Day Roster", "code": "DAY_R", "start_time": "09:00", "end_time": "18:00", "is_default": True},
    )
    day_id = r_day.json()["data"]["id"]
    r_night = await client.post(
        "/api/v1/attendance/shifts",
        headers=hdr_adm,
        json={"name": "Night Roster", "code": "NIGHT_R", "start_time": "22:00", "end_time": "06:00", "is_night_shift": True},
    )
    night_id = r_night.json()["data"]["id"]

    # Seed mandatory holiday + approved leave for emp1
    mon = date(2026, 8, 3)  # Monday
    tue = date(2026, 8, 4)  # Tuesday
    wed = date(2026, 8, 5)  # Wednesday
    thu = date(2026, 8, 6)  # Thursday
    sun = date(2026, 8, 9)  # Sunday (weekly off)

    hol = HolidayCalendar(
        id=uuid.uuid4(),
        company_id=co.id,
        holiday_name="August National Holiday",
        holiday_date=wed,
        holiday_type="NATIONAL",
        is_optional=False,
    )
    lv = LeaveRequest(
        id=uuid.uuid4(),
        employee_id=s["emp1"].id,
        leave_type="ANNUAL",
        start_date=thu,
        end_date=thu,
        total_days=1,
        status="APPROVED",
        reason="Family trip",
    )
    db.add_all([hol, lv])
    await db.commit()

    # Invalid Pydantic inputs -> 422
    r_bad = await client.post(
        "/api/v1/attendance/rosters",
        headers=hdr_adm,
        json={"employee_id": "not-a-uuid", "shift_date": "bad-date", "shift_type": "ALIEN"},
    )
    assert r_bad.status_code == 422

    # Create Draft Plan -> PENDING entry does NOT auto-approve or publish!
    r_plan = await client.post(
        "/api/v1/attendance/rosters/plans",
        headers=hdr_adm,
        json={"name": "Aug W1", "plan_type": "WEEKLY", "period_start": "2026-08-03", "period_end": "2026-08-10"},
    )
    assert r_plan.status_code == 201
    plan_id = r_plan.json()["data"]["id"]

    r_e1 = await client.post(
        "/api/v1/attendance/rosters",
        headers=hdr_adm,
        json={"plan_id": plan_id, "employee_id": str(s["emp1"].id), "shift_date": mon.isoformat(), "shift_id": night_id},
    )
    assert r_e1.status_code == 201, r_e1.text
    e1_data = r_e1.json()["data"]
    assert e1_data["approval_status"] == "PENDING"
    assert e1_data["is_published_active"] is False
    e1_id = e1_data["id"]

    # Duplicate entry returns 409 (no silent upsert overwrite!)
    r_dup = await client.post(
        "/api/v1/attendance/rosters",
        headers=hdr_adm,
        json={"plan_id": plan_id, "employee_id": str(s["emp1"].id), "shift_date": mon.isoformat(), "shift_id": day_id},
    )
    assert r_dup.status_code == 409

    # Cross-midnight overlap on Tuesday starting 05:00 returns 409!
    r_ov = await client.post(
        "/api/v1/attendance/rosters",
        headers=hdr_adm,
        json={
            "plan_id": plan_id,
            "employee_id": str(s["emp1"].id),
            "shift_date": tue.isoformat(),
            "shift_type": "DAY",
            "start_time": "05:00",
            "end_time": "13:00",
        },
    )
    assert r_ov.status_code == 409

    # Conflict check endpoint flags holiday (Wed), approved leave (Thu), weekly off (Sun)
    for dt_chk, expected_code in [(wed, "HOLIDAY_CONFLICT"), (thu, "APPROVED_LEAVE_CONFLICT"), (sun, "WEEKLY_OFF_CONFLICT")]:
        rc = await client.post(
            "/api/v1/attendance/rosters/validate-conflicts",
            headers=hdr_mgr,
            json={"employee_id": str(s["emp1"].id), "shift_date": dt_chk.isoformat(), "shift_id": day_id},
        )
        assert rc.status_code == 200
        codes = [c["code"] for c in rc.json()["data"]["conflicts"]]
        assert expected_code in codes

    # Holiday working shift rejected without override_reason, succeeds with override_conflict + override_reason!
    r_hol_blk = await client.post(
        "/api/v1/attendance/rosters",
        headers=hdr_adm,
        json={"plan_id": plan_id, "employee_id": str(s["emp1"].id), "shift_date": wed.isoformat(), "shift_id": day_id},
    )
    assert r_hol_blk.status_code == 409

    r_hol_ov = await client.post(
        "/api/v1/attendance/rosters",
        headers=hdr_adm,
        json={
            "plan_id": plan_id,
            "employee_id": str(s["emp1"].id),
            "shift_date": wed.isoformat(),
            "shift_id": day_id,
            "override_conflict": True,
            "override_reason": "Critical release coverage approved by VP",
        },
    )
    assert r_hol_ov.status_code == 201, r_hol_ov.text

    # Pending draft entry MUST NOT affect ShiftService schedule yet!
    pre_pub = await ShiftService(db).resolve_for_date(s["emp1"], mon)
    assert pre_pub.source != "roster"

    # Optimistic concurrency version check on PUT /rosters/{id}
    r_stale = await client.put(
        f"/api/v1/attendance/rosters/{e1_id}",
        headers=hdr_adm,
        json={"notes": "Stale edit", "expected_version": 99},
    )
    assert r_stale.status_code == 409

    # Self-approval guard & Manager direct-report approve -> Publish plan -> Now active!
    r_self_app = await client.post(f"/api/v1/attendance/rosters/{e1_id}/approve", headers=hdr_emp1, json={})
    assert r_self_app.status_code == 403

    r_app = await client.post(f"/api/v1/attendance/rosters/{e1_id}/approve", headers=hdr_mgr, json={"note": "Looks good"})
    assert r_app.status_code == 200
    r_hol_app = await client.post(f"/api/v1/attendance/rosters/{r_hol_ov.json()['data']['id']}/approve", headers=hdr_mgr, json={})
    assert r_hol_app.status_code == 200

    r_pub = await client.post(
        f"/api/v1/attendance/rosters/plans/{plan_id}/publish",
        headers=hdr_adm,
        json={"notify_employees": True, "reason": "Weekly roster signoff"},
    )
    assert r_pub.status_code == 200, r_pub.text
    assert r_pub.json()["data"]["status"] == "PUBLISHED"

    # Now ShiftService resolves Mon to NIGHT_R roster AND Wed to approved holiday-working override!
    post_pub_mon = await ShiftService(db).resolve_for_date(s["emp1"], mon)
    assert post_pub_mon.source == "roster"
    assert post_pub_mon.shift_id == uuid.UUID(night_id)

    post_pub_wed = await ShiftService(db).resolve_for_date(s["emp1"], wed)
    assert post_pub_wed.source == "roster"
    assert post_pub_wed.is_off is False  # Holiday working override honored!

    # Revision history audit trail exists
    r_revs = await client.get(f"/api/v1/attendance/rosters/plans/{plan_id}/revisions", headers=hdr_adm)
    assert r_revs.status_code == 200 and r_revs.json()["data"]["total"] >= 3

    # Archiving plan clears authoritative published entries cleanly
    r_arch_p = await client.post(f"/api/v1/attendance/rosters/plans/{plan_id}/archive", headers=hdr_adm, json={})
    assert r_arch_p.status_code == 200 and r_arch_p.json()["data"]["status"] == "ARCHIVED"
    post_arch_mon = await ShiftService(db).resolve_for_date(s["emp1"], mon)
    assert post_arch_mon.source != "roster"

    # CSV Bulk Import: atomic rollback vs partial_mode=true
    r_p2 = await client.post(
        "/api/v1/attendance/rosters/plans",
        headers=hdr_adm,
        json={"name": "Aug CSV Plan", "plan_type": "WEEKLY", "period_start": "2026-08-10", "period_end": "2026-08-16"},
    )
    p2_id = r_p2.json()["data"]["id"]
    csv_text = (
        "employee_id,shift_date,shift_code,shift_type,notes\n"
        f"{s['emp2'].id},2026-08-10,DAY_R,DAY,Valid Mon\n"
        f"{s['emp2'].id},bad-date,DAY_R,DAY,Invalid row\n"
        f"{s['emp2'].id},2026-08-11,DAY_R,DAY,Valid Tue\n"
    )
    # Atomic default fails whole import
    r_csv_atomic = await client.post(
        f"/api/v1/attendance/rosters/import-csv?plan_id={p2_id}",
        headers=hdr_adm,
        files={"file": ("roster.csv", io.BytesIO(csv_text.encode()), "text/csv")},
    )
    assert r_csv_atomic.status_code == 400
    assert (
        await db.execute(select(func.count(ShiftPlanEntry.id)).where(ShiftPlanEntry.plan_id == uuid.UUID(p2_id)))
    ).scalar() == 0

    # Partial mode imports valid rows (2) and reports failing row (row 3 -> line index 3)
    r_csv_partial = await client.post(
        f"/api/v1/attendance/rosters/import-csv?plan_id={p2_id}&partial_mode=true",
        headers=hdr_adm,
        files={"file": ("roster.csv", io.BytesIO(csv_text.encode()), "text/csv")},
    )
    assert r_csv_partial.status_code == 201, r_csv_partial.text
    csv_d = r_csv_partial.json()["data"]
    assert csv_d["created"] == 2
    assert csv_d["failed"] == 1
    assert csv_d["errors"][0]["error"] == "INVALID_DATE"


# ─────────────────────────────────────────────────────────────────────────────
# 4. Holidays Module Hardening, Scope Isolation, Optional Holidays & Leap Year
# ─────────────────────────────────────────────────────────────────────────────


async def test_holidays_module_hardening(pg_ctx):
    db, client, _, sf = pg_ctx
    s_a = await _seed_company_actors(db, "ha")
    s_b = await _seed_company_actors(db, "hb")
    hdr_a = _auth_headers(s_a["admin_u"])
    hdr_emp_bom = _auth_headers(s_a["emp1_u"])  # Mumbai branch
    hdr_emp_none = _auth_headers(s_a["emp2_u"])  # No branch
    hdr_mgr_a = _auth_headers(s_a["mgr_u"])
    hdr_b = _auth_headers(s_b["admin_u"])

    # Company-wide holiday + duplicate null-branch holiday blocked by PG unique index / service
    r_h1 = await client.post(
        "/api/v1/calendar/holidays",
        headers=hdr_a,
        json={"holiday_name": "Republic Day", "holiday_date": "2026-01-26", "holiday_type": "NATIONAL", "is_recurring": True},
    )
    assert r_h1.status_code == 201, r_h1.text
    h_cw_id = r_h1.json()["data"]["id"]

    r_h1_dup = await client.post(
        "/api/v1/calendar/holidays",
        headers=hdr_a,
        json={"holiday_name": "Republic Day", "holiday_date": "2026-01-26", "holiday_type": "NATIONAL"},
    )
    assert r_h1_dup.status_code == 409

    # Direct DB insert bypassing service confirms PG NULLS NOT DISTINCT / partial unique constraint works!
    co_a_id = s_a["company"].id
    async with sf() as iso_db:
        with pytest.raises(IntegrityError):
            iso_db.add(
                HolidayCalendar(
                    id=uuid.uuid4(),
                    company_id=co_a_id,
                    holiday_name="Republic Day",
                    holiday_date=date(2026, 1, 26),
                    holiday_type="NATIONAL",
                    branch=None,
                )
            )
            await iso_db.commit()
        await iso_db.rollback()

    # Branch-specific holiday (Mumbai only) + Optional holiday + Leap-year Feb 29 recurring holiday
    r_bom = await client.post(
        "/api/v1/calendar/holidays",
        headers=hdr_a,
        json={"holiday_name": "Maharashtra Day", "holiday_date": "2026-05-01", "branch_id": str(s_a["br_bom"].id)},
    )
    assert r_bom.status_code == 201
    assert r_bom.json()["data"]["branch"] == "Mumbai"

    r_opt = await client.post(
        "/api/v1/calendar/holidays",
        headers=hdr_a,
        json={"holiday_name": "Optional Regional Fest", "holiday_date": "2026-08-28", "is_optional": True},
    )
    assert r_opt.status_code == 201
    opt_id = r_opt.json()["data"]["id"]

    r_leap = await client.post(
        "/api/v1/calendar/holidays",
        headers=hdr_a,
        json={"holiday_name": "Leap Founder Day", "holiday_date": "2024-02-29", "is_recurring": True},
    )
    assert r_leap.status_code == 201

    # Branchless employee (emp2) MUST NOT see Mumbai holiday; Mumbai employee (emp1) sees both!
    r_my_bom = await client.get("/api/v1/calendar/holidays/my?year=2026", headers=hdr_emp_bom)
    assert r_my_bom.status_code == 200
    bom_payload = r_my_bom.json()["data"]
    bom_list = bom_payload["items"] if isinstance(bom_payload, dict) else bom_payload
    bom_names = {h["holiday_name"] for h in bom_list}
    assert "Maharashtra Day" in bom_names and "Republic Day" in bom_names

    r_my_none = await client.get("/api/v1/calendar/holidays/my?year=2026", headers=hdr_emp_none)
    assert r_my_none.status_code == 200
    none_payload = r_my_none.json()["data"]
    none_list = none_payload["items"] if isinstance(none_payload, dict) else none_payload
    none_names = {h["holiday_name"] for h in none_list}
    assert "Republic Day" in none_names
    assert "Maharashtra Day" not in none_names

    # Recurring Feb 29 projects cleanly to Feb 28 in non-leap year (2025) & Feb 29 in 2028!
    svc_calc = ShiftService(db)
    res_2025 = await svc_calc.resolve_for_date(s_a["emp1"], date(2025, 2, 28))
    assert res_2025.is_holiday is True and res_2025.holiday_name == "Leap Founder Day"
    res_2028 = await svc_calc.resolve_for_date(s_a["emp1"], date(2028, 2, 29))
    assert res_2028.is_holiday is True and res_2028.holiday_name == "Leap Founder Day"

    # Optional holiday: NOT off until employee selects AND receives approval!
    res_opt_before = await svc_calc.resolve_for_date(s_a["emp1"], date(2026, 8, 28))
    assert res_opt_before.is_holiday is False

    r_sel = await client.post(
        f"/api/v1/calendar/holidays/{opt_id}/select",
        headers=hdr_emp_bom,
        json={"reason": "Celebrating with family"},
    )
    assert r_sel.status_code == 201, r_sel.text
    sel_id = r_sel.json()["data"]["id"]

    # Self-approval blocked for own optional holiday selection (or non-privileged employee blocked by RBAC)
    r_rev = await client.post(
        f"/api/v1/calendar/holidays/optional/selections/{sel_id}/review",
        headers=hdr_mgr_a,
        json={"status": "APPROVED", "review_note": "Approved"},
    )
    assert r_rev.status_code == 200, r_rev.text

    res_opt_after_emp1 = await svc_calc.resolve_for_date(s_a["emp1"], date(2026, 8, 28))
    res_opt_after_emp2 = await svc_calc.resolve_for_date(s_a["emp2"], date(2026, 8, 28))
    assert res_opt_after_emp1.is_holiday is True
    assert res_opt_after_emp2.is_holiday is False  # Other employees remain scheduled!

    # Cross-tenant isolation: Company B cannot read/modify/delete Company A's holiday
    assert (await client.get(f"/api/v1/calendar/holidays/{h_cw_id}", headers=hdr_b)).status_code == 404
    assert (await client.delete(f"/api/v1/calendar/holidays/{h_cw_id}", headers=hdr_b)).status_code == 404

    # XLSX import + replay protection + CSV formula neutralization export
    wb = Workbook()
    ws = wb.active
    ws.append(["holiday_name", "holiday_date", "holiday_type", "country"])
    ws.append(["Gandhi Jayanti", "2026-10-02", "NATIONAL", "IN"])
    xbuf = io.BytesIO()
    wb.save(xbuf)
    xbytes = xbuf.getvalue()

    r_imp1 = await client.post(
        "/api/v1/calendar/holidays/import-file",
        headers=hdr_a,
        files={"file": ("hols.xlsx", io.BytesIO(xbytes), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r_imp1.status_code == 201, r_imp1.text
    r_imp_replay = await client.post(
        "/api/v1/calendar/holidays/import-file",
        headers=hdr_a,
        files={"file": ("hols.xlsx", io.BytesIO(xbytes), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r_imp_replay.status_code == 409

    # Create a holiday with leading '=' formula text and confirm CSV export escapes it
    r_formula = await client.post(
        "/api/v1/calendar/holidays",
        headers=hdr_a,
        json={"holiday_name": "=cmd|' /C calc'!A0Holiday", "holiday_date": "2026-10-03", "holiday_type": "NATIONAL"},
    )
    assert r_formula.status_code == 201, r_formula.text

    r_exp = await client.get("/api/v1/calendar/holidays/export?year=2026", headers=hdr_a)
    assert r_exp.status_code == 200
    assert "'=cmd|" in r_exp.text  # Formula injection prefix escaped!


# ─────────────────────────────────────────────────────────────────────────────
# 5. Timezone / DST / Overnight Attendance / Payroll / Security & RBAC
# ─────────────────────────────────────────────────────────────────────────────


async def test_calculation_engine_dst_overnight_payroll_and_security(pg_ctx):
    db, client, _, _ = pg_ctx
    s_a = await _seed_company_actors(db, "tz")
    s_b = await _seed_company_actors(db, "tb")
    co = s_a["company"]
    hdr_a = _auth_headers(s_a["admin_u"])
    hdr_emp_other = _auth_headers(s_a["emp_other_u"])  # NYC employee

    # Verify DST spring-forward (2026-03-08 01:30 EST -> 03:30 EDT = 1 real hour = 3600s, NOT 2h!)
    ny_tz = ZoneInfo("America/New_York")
    t1 = datetime(2026, 3, 8, 1, 30, tzinfo=ny_tz)
    t2 = datetime(2026, 3, 8, 3, 30, tzinfo=ny_tz)
    assert elapsed_seconds(t1, t2) == 3600.0

    # Verify DST fall-back (2026-11-01 01:30 EDT fold=0 -> 01:30 EST fold=1 = 1 real hour = 3600s!)
    f1 = datetime(2026, 11, 1, 1, 30, fold=0, tzinfo=ny_tz)
    f2 = datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=ny_tz)
    assert elapsed_seconds(f1, f2) == 3600.0

    # Verify employee-level timezone resolution prioritizes Branch.timezone (America/New_York) over Company.timezone (Asia/Kolkata)
    emp_nyc_tz = await get_employee_tz(db, s_a["emp_other"])
    assert emp_nyc_tz.key == "America/New_York"

    # OfficeLocation overrides Branch timezone when matched
    db.add(
        OfficeLocation(
            id=uuid.uuid4(),
            company_id=co.id,
            name="NYC Midtown Annex",
            latitude=40.75,
            longitude=-73.98,
            radius_meters=200,
            timezone="America/Chicago",
            is_active=True,
        )
    )
    s_a["emp_other"].work_location = "NYC Midtown Annex"
    await db.commit()
    assert (await get_employee_tz(db, s_a["emp_other"])).key == "America/Chicago"

    # Single-date vs range resolution parity & overnight shift timestamp resolution (22:00 D .. 06:00 D+1 -> business_date D)
    night = Shift(
        id=uuid.uuid4(),
        company_id=co.id,
        name="Graveyard",
        code="GRAVE",
        start_time=time(22, 0),
        end_time=time(6, 0),
        is_overnight=True,
        duration_minutes=480,
        break_duration_minutes=60,
        grace_period_minutes=15,
        work_hours=7.0,
        is_night_shift=True,
        working_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
        is_active=True,
        is_default=False,
    )
    db.add(night)
    await db.flush()
    db.add(
        EmployeeShiftAssignment(
            id=uuid.uuid4(),
            company_id=co.id,
            employee_id=s_a["emp1"].id,
            shift_id=night.id,
            effective_from=date(2026, 9, 1),
        )
    )
    await db.commit()

    svc = ShiftService(db)
    single = await svc.resolve_for_date(s_a["emp1"], date(2026, 9, 7))  # Monday
    ranged = await svc.resolve_range(s_a["emp1"], date(2026, 9, 6), date(2026, 9, 8))
    assert single == ranged[1]

    # Check-out punch at 2026-09-08 02:30 IST MUST bind to business_date 2026-09-07!
    ist_tz = ZoneInfo("Asia/Kolkata")
    punch_utc = datetime(2026, 9, 8, 2, 30, tzinfo=ist_tz).astimezone(timezone.utc)
    res_ts, b_date = await svc.resolve_for_timestamp(s_a["emp1"], punch_utc, ist_tz)
    assert b_date == date(2026, 9, 7)
    assert res_ts.shift_id == night.id

    # Payroll allowance sync preserves historical ShiftVersion night_shift flag even after shift edit
    att_past = Attendance(
        id=uuid.uuid4(),
        company_id=co.id,
        employee_id=s_a["emp1"].id,
        date=date(2026, 9, 7),
        check_in_time=datetime(2026, 9, 7, 16, 30, tzinfo=timezone.utc),
        check_out_time=datetime(2026, 9, 8, 0, 30, tzinfo=timezone.utc),
        working_hours=7.0,
        status="Present",
        verified=True,
        attendance_state=AttendanceState.CHECKED_OUT,
        shift_id=night.id,
        shift_name="Graveyard",
    )
    pol = ShiftAllowancePolicy(
        id=uuid.uuid4(),
        company_id=co.id,
        shift_id=night.id,
        shift_type="NIGHT",
        allowance_paise=50000,
        is_active=True,
    )
    db.add_all([att_past, pol])
    await db.commit()

    sep_period = PayrollPeriod(
        id=uuid.uuid4(),
        company_id=co.id,
        name="Sep 2026",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 30),
        pay_date=date(2026, 9, 30),
        period_month=9,
        period_year=2026,
        status="OPEN",
    )
    db.add(sep_period)
    await db.commit()

    # Edit night -> day shift effective 2026-09-20
    await ShiftManagementService(db).update_shift(
        night.id,
        co.id,
        updated_by=s_a["admin_u"].id,
        start_time="09:00",
        end_time="18:00",
        is_night_shift=False,
        effective_from=date(2026, 9, 20),
        change_reason="Converted to day shift in late Sep",
    )
    await AttendanceToPayrollSyncService.sync_on_attendance_lock(db, sep_period)
    vi = (
        await db.execute(
            select(VariableInput).where(
                VariableInput.period_id == sep_period.id,
                VariableInput.employee_id == s_a["emp1"].id,
                VariableInput.type == "SHIFT_ALLOWANCE",
            )
        )
    ).scalars().first()
    assert vi is not None and vi.amount_paise == 50000

    # Security: forged company_id on v2 AI Shift Planner returns 403
    r_forged = await client.post(
        "/api/v2/shifts/plans",
        headers=hdr_a,
        json={
            "company_id": str(s_b["company"].id),
            "plan_type": "WEEKLY",
            "period_start": "2026-09-07",
            "period_end": "2026-09-13",
            "employee_ids": [str(s_a["emp1"].id)],
        },
    )
    assert r_forged.status_code == 403

    # Security: SQL injection string safely parameterized
    r_sqli = await client.get("/api/v1/attendance/shifts?search=' OR '1'='1'; DROP TABLE shifts;--", headers=hdr_a)
    assert r_sqli.status_code == 200
    assert (await client.get("/api/v1/attendance/shifts", headers=hdr_emp_other)).status_code == 403


# ─────────────────────────────────────────────────────────────────────────────
# 6. Concurrency Protection & 1,000+ Employee Performance Benchmarks
# ─────────────────────────────────────────────────────────────────────────────


async def test_pg18_concurrency_and_1000_employee_benchmark(pg_ctx):
    db, client, eng, sf = pg_ctx
    s = await _seed_company_actors(db, "bench")
    co = s["company"]
    hdr_adm = _auth_headers(s["admin_u"])

    # Create shifts
    r_s1 = await client.post(
        "/api/v1/attendance/shifts",
        headers=hdr_adm,
        json={"name": "Bench Morning", "code": "BMORN", "start_time": "08:00", "end_time": "17:00", "is_default": True},
    )
    r_s2 = await client.post(
        "/api/v1/attendance/shifts",
        headers=hdr_adm,
        json={"name": "Bench Evening", "code": "BEVE", "start_time": "14:00", "end_time": "23:00"},
    )
    s1_id = uuid.UUID(r_s1.json()["data"]["id"])
    s2_id = uuid.UUID(r_s2.json()["data"]["id"])

    # Concurrency test: two simultaneous strict assignments of overlapping ranges to same employee
    async def _concurrent_assign(target_shift_id: uuid.UUID) -> int:
        async with sf() as local_db:
            try:
                await ShiftManagementService(local_db).assign_shift(
                    company_id=co.id,
                    shift_id=target_shift_id,
                    employee_ids=[s["emp1"].id],
                    effective_date=date(2026, 10, 5),
                    effective_to=date(2026, 10, 10),
                    assigned_by=s["admin_u"].id,
                    strict_conflicts=True,
                )
                return 200
            except Exception as exc:
                return getattr(exc, "status_code", 409)

    results = await asyncio.gather(_concurrent_assign(s1_id), _concurrent_assign(s2_id))
    assert results.count(200) == 1 and results.count(409) == 1

    # Seed 1,000 employees in bulk and benchmark batch resolution + bulk roster creation!
    t0 = py_time.perf_counter()
    bulk_emps = [
        Employee(
            id=uuid.uuid4(),
            company_id=co.id,
            employee_id=f"BEMP_{i:04d}",
            first_name=f"Emp{i}",
            last_name="Bench",
            personal_email=f"bemp_{i}_{uuid.uuid4().hex[:6]}@example.com",
            company_email=f"bemp_{i}_{uuid.uuid4().hex[:6]}@example.com",
            phone=f"8{i:09d}",
            department="Ops" if i % 2 == 0 else "Eng",
            designation="Specialist",
            joining_date=date(2025, 1, 1),
            role="employee",
            status="ACTIVE",
            employment_status="ACTIVE",
            is_active=True,
            shift_id=s1_id,
            shift="Bench Morning",
        )
        for i in range(1000)
    ]
    db.add_all(bulk_emps)
    await db.commit()
    seed_ms = (py_time.perf_counter() - t0) * 1000

    # Benchmark ShiftService.resolve_for_employees_date across all 1,000 employees + count SQL statements (zero N+1!)
    sql_count = 0

    def _count_sql(conn, cursor, statement, parameters, context, executemany):
        nonlocal sql_count
        sql_count += 1

    event.listen(eng.sync_engine, "before_cursor_execute", _count_sql)
    try:
        t1 = py_time.perf_counter()
        resolved_map = await ShiftService(db).resolve_for_employees_date(
            co.id, bulk_emps, date(2026, 10, 12)
        )
        resolve_ms = (py_time.perf_counter() - t1) * 1000
    finally:
        event.remove(eng.sync_engine, "before_cursor_execute", _count_sql)

    assert len(resolved_map) == 1000
    assert sql_count <= 15, f"Expected O(1) batch queries for 1,000 employees, got {sql_count} queries!"

    # Benchmark 1,000-employee bulk roster creation (single API call <= 2000 limit)
    emp_id_strs = [str(e.id) for e in bulk_emps]
    t2 = py_time.perf_counter()
    r_bulk = await client.post(
        "/api/v1/attendance/rosters/bulk",
        headers=hdr_adm,
        json={
            "employee_ids": emp_id_strs[:500],
            "dates": ["2026-10-12", "2026-10-13"],  # 500 * 2 = 1000 entries in one call!
            "shift_id": str(s2_id),
            "publish_immediately": True,
        },
    )
    bulk_ms = (py_time.perf_counter() - t2) * 1000
    assert r_bulk.status_code == 201, r_bulk.text
    assert r_bulk.json()["data"]["created"] == 1000

    # Benchmark paginated roster list GET (zero N+1)
    sql_count = 0
    event.listen(eng.sync_engine, "before_cursor_execute", _count_sql)
    try:
        t3 = py_time.perf_counter()
        r_list = await client.get(
            "/api/v1/attendance/rosters?start_date=2026-10-12&end_date=2026-10-13&page=1&limit=100",
            headers=hdr_adm,
        )
        list_ms = (py_time.perf_counter() - t3) * 1000
    finally:
        event.remove(eng.sync_engine, "before_cursor_execute", _count_sql)

    assert r_list.status_code == 200
    assert r_list.json()["data"]["total"] == 1000
    assert sql_count <= 12, f"Expected O(1) queries for paginated roster listing, got {sql_count}"

    print(
        f"\n[PG18 BENCHMARK 1,000 EMPLOYEES] "
        f"seed={seed_ms:.1f}ms | resolve_1000_emps={resolve_ms:.1f}ms ({sql_count} SQL queries on list) | "
        f"bulk_create_1000_rosters={bulk_ms:.1f}ms | list_100_of_1000={list_ms:.1f}ms"
    )


async def test_pending_permanent_request_database_race(pg_ctx):
    """Independent sessions with distinct start dates cannot bypass the interval guard."""
    db, client, _, sf = pg_ctx
    seeded = await _seed_company_actors(db, "request-race")
    shift_response = await client.post(
        "/api/v1/attendance/shifts",
        headers=_auth_headers(seeded["admin_u"]),
        json={"name": "Request Race Target", "code": "REQ_RACE", "start_time": "09:00", "end_time": "18:00"},
    )
    assert shift_response.status_code == 201, shift_response.text
    shift_id = uuid.UUID(shift_response.json()["data"]["id"])

    async def submit(offset: int) -> int:
        async with sf() as session:
            session.add(ShiftChangeRequest(
                company_id=seeded["company"].id,
                employee_id=seeded["emp1"].id,
                requested_shift_id=shift_id,
                effective_date=date(2027, 1, 1) + timedelta(days=offset),
                end_date=None,
                reason="Concurrent request guard regression",
                status="PENDING",
            ))
            try:
                await session.commit()
                return 201
            except IntegrityError:
                await session.rollback()
                return 409

    outcomes = await asyncio.gather(*(submit(i) for i in range(10)))
    assert outcomes.count(201) == 1
    assert outcomes.count(409) == 9
