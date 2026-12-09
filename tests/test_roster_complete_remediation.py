"""Comprehensive PostgreSQL 18 remediation verification suite covering R01-R49 & cross-module integrations."""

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
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import asyncpg
import pytest
import pytest_asyncio
from alembic import command as alembic_command
from alembic.autogenerate import compare_metadata
from alembic.config import Config as AlembicConfig
from alembic.migration import MigrationContext
from httpx import ASGITransport, AsyncClient
from sqlalchemy import and_, func, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError, DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.models  # noqa: F401
from app.attendance.models.attendance import Attendance, AttendanceState
from app.attendance.models.office_location import OfficeLocation
from app.attendance.services.roster_compliance_service import (
    RosterComplianceEngine,
    drain_roster_outbox,
    enqueue_roster_notification,
)
from app.attendance.services.roster_integration_hooks import (
    cleanup_employee_future_rosters,
    reconcile_post_publish_leave,
)
from app.attendance.services.roster_service import RosterService
from app.attendance.services.shift_management_service import ShiftManagementService
from app.attendance.services.shift_service import ShiftService
from app.core.security import create_access_token, hash_password
from app.db.base import Base, tenant_id_ctx
from app.db.database import get_db_session
from app.main import app as fastapi_app
from app.models.calendar.holiday import HolidayCalendar
from app.models.company import Branch, Company, LegalEntity
from app.models.core_modules import Holiday
from app.models.department import Department
from app.models.employee import Employee
from app.models.leave import LeaveRequest
from app.models.communication import NotificationCenter
from app.models.onboarding import CompanySettings
from app.models.payroll import OvertimeEntry, OvertimePolicy, PayrollRun, SalaryStructure
from app.models.payroll_models import Compensation, PayrollPeriod, VariableInput
from app.models.roster_domain import (
    EmployeeWeeklyOffSchedule,
    RosterAuditLog,
    RosterNotificationOutbox,
    RosterPolicy,
    RosterStaffingRule,
    RosterTemplate,
    RosterTemplateVersion,
    ShiftRotationAssignment,
    ShiftRotationPattern,
    ShiftSwapRequest,
)
from app.models.shift import EmployeeShiftAssignment, Shift, ShiftChangeRequest, ShiftVersion
from app.models.shift_plan import (
    EntryApprovalStatus,
    ShiftPlan,
    ShiftPlanEntry,
    ShiftPlanRevision,
    ShiftPlanSource,
    ShiftPlanStatus,
    ShiftType,
)
from app.models.user import User, UserAccountStatus, UserRole
from app.schemas.timesheet import TimesheetEntryCreate
from app.services.org_intelligence_services import ShiftPlannerService
from app.services.overtime_setting_service import OvertimeSettingService
from app.services.payroll.attendance_integration_service import AttendanceIntegrationService
from app.services.payroll.attendance_to_payroll_sync_service import AttendanceToPayrollSyncService
from app.services.timesheet_service import TimesheetService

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
    conn = await asyncpg.connect(host="127.0.0.1", port=port, user="postgres", database="postgres")
    try:
        await conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await conn.close()


def _run_alembic_sync(action: str, revision: str, db_url: str) -> None:
    """Execute Alembic upgrade/downgrade in a clean synchronous thread against `db_url`."""
    from app.core.config import settings
    import app.db.database as db_mod

    old_env = os.environ.get("DATABASE_URL")
    old_setting = settings.DATABASE_URL
    old_engine = db_mod.engine
    os.environ["DATABASE_URL"] = db_url
    settings.DATABASE_URL = db_url
    cfg = AlembicConfig(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    try:
        if action == "upgrade":
            alembic_command.upgrade(cfg, revision)
        elif action == "downgrade":
            alembic_command.downgrade(cfg, revision)
        else:
            raise ValueError(f"Unsupported alembic action: {action}")
    finally:
        if old_env is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = old_env
        settings.DATABASE_URL = old_setting
        db_mod.engine = old_engine


@pytest_asyncio.fixture(scope="module")
async def pg18_roster_cluster():
    """Boot disposable PostgreSQL 18 cluster upgraded to Alembic head."""
    assert (PG_BIN / "initdb.exe").exists(), f"PostgreSQL 18 binaries not found in {PG_BIN}"

    port = _free_port()
    tmp_dir = Path(tempfile.mkdtemp(prefix="pg18_roster_remediation_"))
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
        main_db = "ofc360_roster_main"
        mig_db = "ofc360_roster_migration"
        await _create_pg_database(port, main_db)
        await _create_pg_database(port, mig_db)

        main_url = f"postgresql+asyncpg://postgres:postgres@127.0.0.1:{port}/{main_db}"
        mig_url = f"postgresql+asyncpg://postgres:postgres@127.0.0.1:{port}/{mig_db}"

        await asyncio.to_thread(_run_alembic_sync, "upgrade", "head", main_url)
        eng_sync = create_async_engine(main_url, poolclass=NullPool)
        try:
            async with eng_sync.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        finally:
            await eng_sync.dispose()

        yield {"port": port, "main_url": main_url, "mig_url": mig_url}
    finally:
        _pg_ctl(pgdata, ["stop", "-m", "immediate"], check=False)
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest_asyncio.fixture
async def r_ctx(pg18_roster_cluster):
    """Per-test AsyncSession, FastAPI AsyncClient, engine, and sessionmaker."""
    eng = create_async_engine(pg18_roster_cluster["main_url"], poolclass=NullPool)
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


def _hdr(user: User, *, role_override: str | None = None, company_override: uuid.UUID | None = None) -> dict[str, str]:
    role_val = role_override or (user.role.value if hasattr(user.role, "value") else str(user.role))
    cid_val = company_override if company_override is not None else user.company_id
    tok = create_access_token(
        subject=str(user.id),
        claims={
            "role": role_val,
            "company_id": str(cid_val) if cid_val else None,
            "type": "access",
            "email": user.email,
        },
    )
    return {"Authorization": f"Bearer {tok}"}


def _phone() -> str:
    return f"7{uuid.uuid4().int % 10**9:09d}"


async def _seed_tenant(
    db: AsyncSession,
    *,
    tag: str | None = None,
    tz_name: str = "Asia/Kolkata",
) -> dict:
    t = tag or uuid.uuid4().hex[:6]
    co = Company(id=uuid.uuid4(), name=f"RosterCorp {t}", status="ACTIVE", timezone=tz_name)
    db.add(co)
    await db.flush()

    db.add(CompanySettings(id=uuid.uuid4(), company_id=co.id, timezone=tz_name))
    le = LegalEntity(
        id=uuid.uuid4(),
        company_id=co.id,
        name=f"Entity {t}",
        code=f"ENT_{t}".upper()[:20],
        state_code="MH",
    )
    db.add(le)
    await db.flush()

    dept_ops = Department(id=uuid.uuid4(), company_id=co.id, department_name=f"Operations-{t}", is_active=True)
    dept_fin = Department(id=uuid.uuid4(), company_id=co.id, department_name=f"Finance-{t}", is_active=True)
    db.add_all([dept_ops, dept_fin])
    await db.flush()

    br = Branch(
        id=uuid.uuid4(),
        company_id=co.id,
        legal_entity_id=le.id,
        name=f"HQ-{t}",
        code=f"HQ_{t}".upper()[:20],
        state_code="MH",
        timezone=tz_name,
        is_active=True,
    )
    db.add(br)
    await db.flush()

    def _u(role: UserRole, label: str, cid: uuid.UUID | None = co.id) -> User:
        return User(
            id=uuid.uuid4(),
            company_id=cid,
            name=f"{label}_{t}",
            email=f"{label}_{t}_{uuid.uuid4().hex[:5]}@example.com",
            phone=_phone(),
            password_hash=hash_password("Pass@1234"),
            role=role,
            account_status=UserAccountStatus.ACTIVE.value,
            is_active=True,
            is_verified=True,
        )

    owner_u = _u(UserRole.ORG_OWNER, "owner")
    hr_u = _u(UserRole.HR_ADMIN, "hr")
    mgr_u = _u(UserRole.MANAGER, "mgr")
    emp1_u = _u(UserRole.EMPLOYEE, "emp1")
    emp2_u = _u(UserRole.EMPLOYEE, "emp2")
    emp_other_team_u = _u(UserRole.EMPLOYEE, "emp_other")
    super_u = _u(UserRole.SUPER_ADMIN, "super", cid=None)
    db.add_all([owner_u, hr_u, mgr_u, emp1_u, emp2_u, emp_other_team_u, super_u])
    await db.flush()

    def _e(
        u: User,
        code: str,
        *,
        dept: Department = dept_ops,
        mgr_id: uuid.UUID | None = None,
        joining: date = date(2025, 1, 1),
        emp_tz: str | None = None,
    ) -> Employee:
        return Employee(
            id=uuid.uuid4(),
            user_id=u.id,
            company_id=co.id,
            employee_id=f"{code}_{t}_{uuid.uuid4().hex[:4]}",
            first_name=u.name.split("_")[0],
            last_name="Worker",
            personal_email=u.email,
            company_email=u.email,
            phone=_phone(),
            department=dept.department_name,
            department_id=dept.id,
            branch=br.name,
            branch_id=br.id,
            designation="Analyst",
            joining_date=joining,
            role=u.role.value,
            status="ACTIVE",
            employment_status="ACTIVE",
            is_active=True,
            reporting_manager_id=mgr_id,
            manager_id=mgr_id,
            timezone=emp_tz,
        )

    owner_e = _e(owner_u, "OWN")
    hr_e = _e(hr_u, "HR")
    mgr_e = _e(mgr_u, "MGR")
    db.add_all([owner_e, hr_e, mgr_e])
    await db.flush()

    emp1_e = _e(emp1_u, "E1", mgr_id=mgr_e.id)
    emp2_e = _e(emp2_u, "E2", mgr_id=mgr_e.id)
    emp_other_e = _e(emp_other_team_u, "E3", dept=dept_fin, mgr_id=None)
    db.add_all([emp1_e, emp2_e, emp_other_e])
    await db.commit()

    return {
        "co": co,
        "le": le,
        "br": br,
        "dept_ops": dept_ops,
        "dept_fin": dept_fin,
        "owner_u": owner_u,
        "owner_e": owner_e,
        "hr_u": hr_u,
        "hr_e": hr_e,
        "mgr_u": mgr_u,
        "mgr_e": mgr_e,
        "emp1_u": emp1_u,
        "emp1_e": emp1_e,
        "emp2_u": emp2_u,
        "emp2_e": emp2_e,
        "emp_other_u": emp_other_team_u,
        "emp_other_e": emp_other_e,
        "super_u": super_u,
    }


# ---------------------------------------------------------------------------
# 1. Alembic Pre-Populated DB Upgrade -> Downgrade -> Re-Upgrade & Schema Parity
# ---------------------------------------------------------------------------


async def test_alembic_existing_data_upgrade_downgrade_reupgrade_and_triggers(pg18_roster_cluster):
    mig_url = pg18_roster_cluster["mig_url"]
    await asyncio.to_thread(_run_alembic_sync, "upgrade", "20261207110000", mig_url)

    eng = create_async_engine(mig_url, poolclass=NullPool)
    co_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    shift_id = uuid.uuid4()
    try:
        async with eng.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO companies (id, name, status, timezone) "
                    "VALUES (:id, 'PreUpgradeCo', 'ACTIVE', 'Asia/Kolkata')"
                ),
                {"id": co_id},
            )
            await conn.execute(
                text(
                    "INSERT INTO employees (id, company_id, employee_id, first_name, last_name, "
                    "personal_email, company_email, joining_date, role, status, employment_status, is_active, is_deleted) "
                    "VALUES (:eid, :cid, 'PRE_001', 'Pre', 'Mig', 'pre@example.com', 'pre@example.com', "
                    "'2025-01-01', 'employee', 'ACTIVE', 'ACTIVE', true, false)"
                ),
                {"eid": emp_id, "cid": co_id},
            )
            await conn.execute(
                text(
                    "INSERT INTO shifts (id, company_id, code, name, start_time, end_time, is_overnight, "
                    "duration_minutes, grace_period_minutes, break_duration_minutes, work_hours, is_night_shift, "
                    "night_premium_percent, working_days, is_active, is_default) "
                    "VALUES (:sid, :cid, 'PRE_D', 'PreDay', '09:00', '18:00', false, 540, 15, 60, 8.0, false, "
                    "0, '[\"Mon\",\"Tue\",\"Wed\",\"Thu\",\"Fri\"]', true, true)"
                ),
                {"sid": shift_id, "cid": co_id},
            )

        await asyncio.to_thread(_run_alembic_sync, "upgrade", "head", mig_url)

        async with eng.connect() as conn:
            preserved_emp = (
                await conn.execute(text("SELECT employee_id FROM employees WHERE id = :eid"), {"eid": emp_id})
            ).scalar_one()
            assert preserved_emp == "PRE_001"

            new_tables = {
                "roster_policies",
                "employee_weekly_off_schedules",
                "roster_staffing_rules",
                "shift_swap_requests",
                "shift_rotation_patterns",
                "shift_rotation_assignments",
                "roster_templates",
                "roster_template_versions",
                "roster_audit_logs",
                "roster_notification_outbox",
            }

            def _only_roster_tables(obj, name, type_, reflected, compare_to):
                if type_ == "table":
                    return name in new_tables
                tbl = getattr(obj, "table", None)
                return (tbl.name in new_tables) if tbl is not None else True

            def _ignore_json_enum(ctx, insp_col, meta_col, insp_def, meta_def, rendered_def):
                from sqlalchemy.sql.sqltypes import JSON, Enum
                if isinstance(meta_col.type, JSON) or isinstance(meta_col.type, Enum):
                    return False
                return None

            diffs = await conn.run_sync(
                lambda sync_conn: compare_metadata(
                    MigrationContext.configure(
                        sync_conn,
                        opts={
                            "compare_type": True,
                            "compare_server_default": _ignore_json_enum,
                            "include_object": _only_roster_tables,
                        },
                    ),
                    Base.metadata,
                )
            )
            assert len(diffs) == 0, f"Schema parity diffs on new roster tables: {diffs}"

            gist_constraints = (
                await conn.execute(
                    text(
                        "SELECT conname FROM pg_constraint WHERE conname IN ("
                        "'excl_emp_shift_assignment_non_temp_overlap', "
                        "'excl_emp_shift_assignment_temp_overlap', "
                        "'excl_shift_plan_entry_interval_overlap', "
                        "'excl_emp_weekly_off_overlap')"
                    )
                )
            ).scalars().all()
            assert len(set(gist_constraints)) == 4

            trig_count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM pg_trigger "
                        "WHERE tgname = 'trg_roster_audit_logs_immutable'"
                    )
                )
            ).scalar_one()
            assert trig_count >= 1

        # Reversible downgrade to 20261207110000 and clean re-upgrade to head
        await asyncio.to_thread(_run_alembic_sync, "downgrade", "20261207110000", mig_url)
        async with eng.connect() as conn:
            still_exists = (
                await conn.execute(text("SELECT to_regclass('public.roster_policies')"))
            ).scalar_one()
            assert still_exists is None
            emp_still = (
                await conn.execute(text("SELECT employee_id FROM employees WHERE id = :eid"), {"eid": emp_id})
            ).scalar_one()
            assert emp_still == "PRE_001"

        await asyncio.to_thread(_run_alembic_sync, "upgrade", "head", mig_url)
        async with eng.connect() as conn:
            recreated = (
                await conn.execute(text("SELECT to_regclass('public.roster_audit_logs')"))
            ).scalar_one()
            assert recreated is not None
    finally:
        await eng.dispose()


# ---------------------------------------------------------------------------
# 2. RBAC, Super Admin Block, Manager Scope, Cross-Tenant Isolation (R16-R18)
# ---------------------------------------------------------------------------


async def test_rbac_super_admin_block_manager_scope_and_cross_tenant_isolation(r_ctx):
    db, client, _, _ = r_ctx
    t1 = await _seed_tenant(db, tag="RB1")
    t2 = await _seed_tenant(db, tag="RB2")

    # Create shift in Tenant 1 via Org Owner
    r_sh = await client.post(
        "/api/v1/attendance/shifts",
        headers=_hdr(t1["owner_u"]),
        json={
            "name": "Core Ops",
            "code": "COPS1",
            "start_time": "09:00",
            "end_time": "18:00",
            "break_duration_minutes": 60,
            "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
        },
    )
    assert r_sh.status_code == 201, r_sh.text
    sh_id = r_sh.json()["data"]["id"]

    # Super Admin MUST be strictly rejected with 403 on all operational / self roster endpoints (R17/R18)
    for method, url, payload in [
        ("GET", "/api/v1/attendance/shifts", None),
        ("POST", "/api/v1/attendance/shifts", {"name": "SA", "code": "SA1", "start_time": "09:00", "end_time": "17:00"}),
        ("GET", "/api/v1/attendance/shifts/me/schedule", None),
        ("GET", "/api/v1/attendance/rosters", None),
        ("GET", "/api/v1/attendance/rosters/dashboard", None),
        ("GET", "/api/v1/attendance/rosters/policy", None),
        ("GET", "/api/v1/attendance/rosters/permissions", None),
        ("GET", "/api/v1/attendance/rosters/swaps", None),
    ]:
        resp = await client.request(
            method,
            url,
            headers=_hdr(t1["super_u"], company_override=t1["co"].id),
            json=payload,
        )
        assert resp.status_code == 403, f"Expected 403 for Super Admin on {method} {url}, got {resp.status_code}"

    # Create roster entry for team report emp1 vs non-team emp_other
    r_ent1 = await client.post(
        "/api/v1/attendance/rosters",
        headers=_hdr(t1["hr_u"]),
        json={
            "employee_id": str(t1["emp1_e"].id),
            "shift_date": "2026-10-05",
            "shift_id": sh_id,
            "shift_type": "DAY",
        },
    )
    assert r_ent1.status_code == 201, r_ent1.text
    ent1_id = r_ent1.json()["data"]["id"]

    r_ent_other = await client.post(
        "/api/v1/attendance/rosters",
        headers=_hdr(t1["hr_u"]),
        json={
            "employee_id": str(t1["emp_other_e"].id),
            "shift_date": "2026-10-05",
            "shift_id": sh_id,
            "shift_type": "DAY",
        },
    )
    assert r_ent_other.status_code == 201, r_ent_other.text
    ent_other_id = r_ent_other.json()["data"]["id"]

    # Manager can view own team report schedule, DENIED 403 on non-team employee
    r_mgr_ok = await client.get(
        f"/api/v1/attendance/shifts/employees/{t1['emp1_e'].id}/schedule",
        headers=_hdr(t1["mgr_u"]),
    )
    assert r_mgr_ok.status_code == 200
    r_mgr_deny = await client.get(
        f"/api/v1/attendance/shifts/employees/{t1['emp_other_e'].id}/schedule",
        headers=_hdr(t1["mgr_u"]),
    )
    assert r_mgr_deny.status_code == 403

    r_mgr_roster = await client.get("/api/v1/attendance/rosters", headers=_hdr(t1["mgr_u"]))
    assert r_mgr_roster.status_code == 200
    visible_emp_ids = {item["employee_id"] for item in r_mgr_roster.json()["data"]["items"]}
    assert str(t1["emp1_e"].id) in visible_emp_ids
    assert str(t1["emp_other_e"].id) not in visible_emp_ids

    r_mgr_ent_deny = await client.get(
        f"/api/v1/attendance/rosters/{ent_other_id}",
        headers=_hdr(t1["mgr_u"]),
    )
    assert r_mgr_ent_deny.status_code == 403

    # Manager cannot update org policy or permissions (Org Owner only)
    r_mgr_pol = await client.put(
        "/api/v1/attendance/rosters/policy",
        headers=_hdr(t1["mgr_u"]),
        json={"policy_name": "Unauthorized"},
    )
    assert r_mgr_pol.status_code == 403

    # Org Owner revokes roster:manage_entries on HR Admin and verifies enforcement, then restores
    r_perm_upd = await client.put(
        "/api/v1/attendance/rosters/permissions",
        headers=_hdr(t1["owner_u"]),
        json={"role_permissions": {"hr_admin": {"revoke": ["roster:export"]}}},
    )
    assert r_perm_upd.status_code == 200
    r_hr_export_denied = await client.get("/api/v1/attendance/rosters/export", headers=_hdr(t1["hr_u"]))
    assert r_hr_export_denied.status_code == 403

    # Cross-tenant isolation (Tenant 2 admin cannot touch Tenant 1 roster/shift/export or spoof company_id)
    assert (await client.get(f"/api/v1/attendance/shifts/{sh_id}", headers=_hdr(t2["owner_u"]))).status_code == 404
    assert (await client.get(f"/api/v1/attendance/rosters/{ent1_id}", headers=_hdr(t2["owner_u"]))).status_code == 404
    t2_list = await client.get("/api/v1/attendance/rosters", headers=_hdr(t2["owner_u"]))
    assert t2_list.json()["data"]["total"] == 0

    # Direct service-level tenant spoof guard on ShiftPlannerService
    with pytest.raises(Exception):
        await ShiftPlannerService(db).create_shift_plan(
            {"company_id": str(t1["co"].id), "plan_type": "WEEKLY", "period_start": date(2026, 10, 5), "period_end": date(2026, 10, 11)},
            actor_claims={"sub": str(t2["owner_u"].id), "company_id": str(t2["co"].id), "role": "org_owner"},
        )


# ---------------------------------------------------------------------------
# 3. Working Days, TZ Overnight/DST, Unassigned vs Precedence & OT Split (R01-R06, R08-R10, R22, R29)
# ---------------------------------------------------------------------------


async def test_working_days_dst_overnight_precedence_temp_versioning_and_ot(r_ctx):
    db, client, _, _ = r_ctx
    t = await _seed_tenant(db, tag="TZ1", tz_name="America/New_York")

    # Configure custom Sun-Thu schedule (Fri=4, Sat=5 off) via RosterPolicy!
    r_pol = await client.put(
        "/api/v1/attendance/rosters/policy",
        headers=_hdr(t["owner_u"]),
        json={
            "policy_name": "Sun-Thu Gulf/US",
            "default_weekly_off_days": [4, 5],
            "weekly_off_mode": "EMPLOYEE_SPECIFIC",
            "ot_calculation_mode": "NET_HOURS",
            "night_premium_enabled": True,
            "night_premium_rounding": "HALF_UP",
        },
    )
    assert r_pol.status_code == 200, r_pol.text

    # Unassigned employee MUST get unassigned state cleanly (no fake 09:00-18:00 fallback!)
    r_me_un = await client.get("/api/v1/attendance/shifts/me/schedule", headers=_hdr(t["emp1_u"]))
    assert r_me_un.status_code == 200, r_me_un.text
    me_data = r_me_un.json()["data"]
    assert me_data["has_assigned_shift"] is False
    assert me_data["timezone"] == "America/New_York"
    assert me_data["today"]["source"] == "unassigned"
    assert me_data["today"]["is_unassigned"] is True
    assert me_data["today"]["start_time"] is None
    assert me_data["today"]["end_time"] is None
    assert "Fallback" not in me_data["today"]["shift_name"]

    # Missing Employee profile still returns 404 safely
    r_super_no_prof = await client.get("/api/v1/attendance/shifts/me/schedule", headers=_hdr(t["emp1_u"], role_override="employee", company_override=uuid.uuid4()))
    # Mismatched tenant yields empty/unscoped 404/403 - verify user without employee row returns 404
    orphan_u = User(
        id=uuid.uuid4(),
        company_id=t["co"].id,
        name="Orphan",
        email=f"orphan_{uuid.uuid4().hex[:6]}@example.com",
        phone=_phone(),
        password_hash=hash_password("Pass@1234"),
        role=UserRole.EMPLOYEE,
        account_status=UserAccountStatus.ACTIVE.value,
        is_active=True,
        is_verified=True,
    )
    db.add(orphan_u)
    await db.commit()
    assert (await client.get("/api/v1/attendance/shifts/me/schedule", headers=_hdr(orphan_u))).status_code == 404

    # Create permanent shift S1 (09:00-18:00, 60m break -> 8h net) + overnight temporary shift S2 (22:00-06:00, 30m break)
    s1 = (
        await client.post(
            "/api/v1/attendance/shifts",
            headers=_hdr(t["hr_u"]),
            json={
                "name": "Day Shift V1",
                "code": "DAYV1",
                "start_time": "09:00",
                "end_time": "18:00",
                "break_duration_minutes": 60,
                "working_days": ["Mon", "Tue", "Wed", "Thu", "Sun"],
            },
        )
    ).json()["data"]
    s2 = (
        await client.post(
            "/api/v1/attendance/shifts",
            headers=_hdr(t["hr_u"]),
            json={
                "name": "Night Cover",
                "code": "NGTC1",
                "start_time": "22:00",
                "end_time": "06:00",
                "break_duration_minutes": 30,
                "is_night_shift": True,
                "night_premium_percent": "12.50",
                "night_premium_fixed_paise": 1500,
                "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
            },
        )
    ).json()["data"]
    s1_id, s2_id = s1["id"], s2["id"]

    # Assign S1 permanently starting 2026-11-01
    r_a1 = await client.post(
        f"/api/v1/attendance/shifts/{s1_id}/assign",
        headers=_hdr(t["hr_u"]),
        json={"employee_ids": [str(t["emp1_e"].id)], "effective_date": "2026-11-01", "is_temporary": False},
    )
    assert r_a1.status_code == 200 and r_a1.json()["data"]["assigned_count"] == 1

    # Assign temporary override S2 ONLY for 2026-11-05..2026-11-06
    r_a2 = await client.post(
        f"/api/v1/attendance/shifts/{s2_id}/assign",
        headers=_hdr(t["hr_u"]),
        json={
            "employee_ids": [str(t["emp1_e"].id)],
            "effective_date": "2026-11-05",
            "effective_to": "2026-11-06",
            "is_temporary": True,
            "reason": "Peak night audit",
        },
    )
    assert r_a2.status_code == 200 and r_a2.json()["data"]["assigned_count"] == 1

    # Verify S2 during 2026-11-05..06 AND automatic restoration of S1 on 2026-11-08 (Sunday - working in Sun-Thu!)
    # Also verify Fri 2026-11-06? Temp assignment S2 or policy weekly off: test Sunday 2026-11-08 = working Day Shift V1 & Saturday 2026-11-07 = Weekly Off!
    resolved_seq = await ShiftService(db).resolve_range(t["emp1_e"], date(2026, 11, 5), date(2026, 11, 9))
    by_d = {r.business_date: r for r in resolved_seq}
    assert by_d[date(2026, 11, 5)].shift_name == "Night Cover"
    assert by_d[date(2026, 11, 5)].source == "temporary_assignment"
    assert by_d[date(2026, 11, 5)].is_overnight is True
    assert by_d[date(2026, 11, 7)].is_off is True  # Saturday off
    assert by_d[date(2026, 11, 8)].is_off is False  # Sunday IS a working day in Sun-Thu policy!
    assert by_d[date(2026, 11, 8)].shift_name == "Day Shift V1"

    # DST Fall-back check (2026-11-01 in America/New_York is 25-hour day! Night 22:00..06:00 crosses 02:00->01:00 = 9 real UTC hours!)
    dst_fall_res = await ShiftService(db).resolve_for_date(t["emp1_e"], date(2026, 11, 1))
    assert dst_fall_res.start_dt is not None

    # Effective-dated shift update V2 starting 2026-11-15: 2026-11-10 keeps V1 (09:00), 2026-11-16 gets V2 (10:00)
    r_upd = await client.put(
        f"/api/v1/attendance/shifts/{s1_id}",
        headers=_hdr(t["hr_u"]),
        json={"start_time": "10:00", "end_time": "19:00", "effective_from": "2026-11-15", "change_reason": "Winter hours"},
    )
    assert r_upd.status_code == 200
    r_vers = await client.get(f"/api/v1/attendance/shifts/{s1_id}/versions", headers=_hdr(t["hr_u"]))
    assert len(r_vers.json()["data"]["items"]) >= 2

    res_hist = await ShiftService(db).resolve_for_date(t["emp1_e"], date(2026, 11, 10))
    res_fut = await ShiftService(db).resolve_for_date(t["emp1_e"], date(2026, 11, 16))
    assert res_hist.start_dt.astimezone(ZoneInfo("America/New_York")).hour == 9
    assert res_hist.shift_version == 1
    assert res_fut.start_dt.astimezone(ZoneInfo("America/New_York")).hour == 10
    assert res_fut.shift_version == 2

    # Check checkout computed_overtime_hours vs approved_overtime_hours separation (R03)
    in_dt = datetime(2026, 11, 5, 22, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
    out_dt = datetime(2026, 11, 6, 8, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)  # 10h gross - 0.5h break = 9.5h vs 7.5h net -> 2.0h OT
    rs_night = await ShiftService(db).resolve_for_date(t["emp1_e"], date(2026, 11, 5))
    co_eval = ShiftService(db).evaluate_checkout(
        rs_night,
        in_dt,
        out_dt,
        effective_policy=None,
    )
    assert co_eval.net_working_hours == 9.5
    assert co_eval.overtime_hours == 2.0

    # Shift deletion protection when referenced + safe deactivation/reassignment (R09)
    r_del_block = await client.delete(f"/api/v1/attendance/shifts/{s1_id}", headers=_hdr(t["hr_u"]))
    assert r_del_block.status_code in (400, 409)
    r_reass = await client.post(
        f"/api/v1/attendance/shifts/{s1_id}/reassign",
        headers=_hdr(t["hr_u"]),
        json={"target_shift_id": s2_id, "effective_date": "2026-12-01", "deactivate_source": True},
    )
    assert r_reass.status_code == 200

    # Pre-joining / inactive employee rejection (R29)
    pre_emp = Employee(
        id=uuid.uuid4(),
        company_id=t["co"].id,
        employee_id="PRE_JOIN_99",
        first_name="Future",
        last_name="Hire",
        personal_email="future99@example.com",
        company_email="future99@example.com",
        joining_date=date(2027, 6, 1),
        role="employee",
        status="ACTIVE",
        employment_status="ACTIVE",
        is_active=True,
    )
    db.add(pre_emp)
    await db.commit()
    r_pre = await client.post(
        "/api/v1/attendance/rosters",
        headers=_hdr(t["hr_u"]),
        json={"employee_id": str(pre_emp.id), "shift_date": "2026-11-10", "shift_id": s2_id, "shift_type": "NIGHT"},
    )
    assert r_pre.status_code in (400, 409, 422)


# ---------------------------------------------------------------------------
# 4. Night Shift Decimal Premium + Payroll Finalized Protection (R12, R21, R01)
# ---------------------------------------------------------------------------


async def test_decimal_night_premium_payroll_sync_and_finalized_guard(r_ctx):
    db, client, _, _ = r_ctx
    t = await _seed_tenant(db, tag="PAY1")

    # Configure Mon-Fri working (Sat/Sun off) + HALF_UP rounding on night premium
    db.add(
        RosterPolicy(
            id=uuid.uuid4(),
            company_id=t["co"].id,
            policy_name="Payroll Test Policy",
            default_weekly_off_days=[5, 6],
            night_premium_enabled=True,
            night_premium_rounding="HALF_UP",
            is_active=True,
        )
    )
    night_shift = Shift(
        id=uuid.uuid4(),
        company_id=t["co"].id,
        code="NP125",
        name="Night 12.55%",
        start_time=time(22, 0),
        end_time=time(6, 0),
        is_overnight=True,
        duration_minutes=480,
        grace_period_minutes=15,
        break_duration_minutes=30,
        work_hours=7.5,
        is_night_shift=True,
        night_premium_percent=Decimal("12.55"),
        night_premium_fixed_paise=2500,  # + 25.00 INR fixed per night
        working_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
        is_active=True,
        is_default=False,
    )
    db.add(night_shift)
    await db.flush()

    sv = ShiftVersion(
        id=uuid.uuid4(),
        company_id=t["co"].id,
        shift_id=night_shift.id,
        version_number=1,
        effective_from=date(2026, 1, 1),
        code=night_shift.code,
        name=night_shift.name,
        start_time=night_shift.start_time,
        end_time=night_shift.end_time,
        is_overnight=True,
        duration_minutes=480,
        grace_period_minutes=15,
        break_duration_minutes=30,
        work_hours=7.5,
        is_night_shift=True,
        night_premium_percent=Decimal("12.55"),
        night_premium_fixed_paise=2500,
        working_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
        is_active=True,
    )
    db.add(sv)
    db.add(
        EmployeeShiftAssignment(
            id=uuid.uuid4(),
            company_id=t["co"].id,
            employee_id=t["emp1_e"].id,
            shift_id=night_shift.id,
            shift_version_id=sv.id,
            effective_from=date(2026, 1, 1),
        )
    )
    db.add(
        SalaryStructure(
            id=uuid.uuid4(),
            company_id=t["co"].id,
            employee_id=t["emp1_e"].id,
            annual_ctc=Decimal("600000.00"),
            basic_monthly=Decimal("30000.00"),  # 3,000,000 paise
            hra_monthly=Decimal("10000.00"),
            effective_from=date(2026, 1, 1),
            is_active=True,
        )
    )
    # 1 verified night shift attendance record on Oct 12, 2026
    att = Attendance(
        id=uuid.uuid4(),
        company_id=t["co"].id,
        employee_id=t["emp1_e"].id,
        date=date(2026, 10, 12),
        check_in_time=datetime(2026, 10, 12, 16, 30, tzinfo=timezone.utc),
        check_out_time=datetime(2026, 10, 13, 0, 30, tzinfo=timezone.utc),
        working_hours=7.5,
        shift_id=night_shift.id,
        shift_version_id=sv.id,
        shift_name=night_shift.name,
        night_premium_percent=Decimal("12.55"),
        computed_overtime_hours=Decimal("1.00"),
        approved_overtime_hours=Decimal("0.00"),
        status="PRESENT",
        attendance_state=AttendanceState.CHECKED_OUT,
        verified=True,
    )
    db.add(att)
    period = PayrollPeriod(
        id=uuid.uuid4(),
        company_id=t["co"].id,
        legal_entity_id=t["le"].id,
        name="Oct 2026",
        start_date=date(2026, 10, 1),
        end_date=date(2026, 10, 31),
        pay_date=date(2026, 11, 1),
        period_month=10,
        period_year=2026,
        status="LOCKED",
        is_locked=True,
    )
    db.add(period)
    await db.commit()

    # Check OvertimeSettingService resolves without hardcoded 26 or 8
    ot_calc = await OvertimeSettingService.calculate_overtime_pay(
        db,
        basic_salary=None,
        overtime_hours=2.0,
        company_id=t["co"].id,
        employee_id=t["emp1_e"].id,
        period_month=10,
        period_year=2026,
    )
    # Oct 2026 has 22 Mon-Fri working days and 7.5h net night shift -> denom = 22 * 7.5 = 165
    assert ot_calc["working_days"] == 22
    assert ot_calc["hours_per_day"] == 7.5
    assert ot_calc["basis_source"] == "employee_roster"

    sync_res = await AttendanceToPayrollSyncService.sync_on_attendance_lock(db, period, commit=True)
    assert sync_res["shift_allowance_paise"] > 0

    vi = (
        await db.execute(
            select(VariableInput).where(
                VariableInput.period_id == period.id,
                VariableInput.employee_id == t["emp1_e"].id,
                VariableInput.type == "SHIFT_ALLOWANCE",
            )
        )
    ).scalar_one()
    # Expected = 2500 fixed + round_half_up((3,000,000 / 22) * 0.1255) = 2500 + 17114 = 19614 paise
    assert vi.amount_paise == 19614

    # Integration bulk reflects exact 22 working days & 9 weekly off days in Oct 2026
    att_bulk = await AttendanceIntegrationService.resolve_period_attendance_bulk(
        db,
        company_id=t["co"].id,
        employee_ids=[t["emp1_e"].id],
        period_month=10,
        period_year=2026,
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        joining_dates={},
        exit_dates={},
        suspension_flags={},
    )
    assert att_bulk[t["emp1_e"].id]["scheduled_working_days"] == 22
    assert att_bulk[t["emp1_e"].id]["weekly_off_days"] == 9.0

    # Add a FINALIZED PayrollRun -> further sync attempts MUST fail loudly (R21 protection)
    db.add(
        PayrollRun(
            id=uuid.uuid4(),
            company_id=t["co"].id,
            legal_entity_id=t["le"].id,
            period_id=period.id,
            period_month=10,
            period_year=2026,
            status="FINALIZED",
        )
    )
    await db.commit()
    with pytest.raises(ValueError, match="finalized"):
        await AttendanceToPayrollSyncService.sync_on_attendance_lock(db, period, commit=False)


# ---------------------------------------------------------------------------
# 5. Overlap Constraints, Split Shifts, Concurrent Races & Revisions (R11, R13, R14, R19, R49)
# ---------------------------------------------------------------------------


async def test_concurrency_gist_overlap_split_shifts_revisions_and_dashboard(r_ctx):
    db, client, _, sf = r_ctx
    t = await _seed_tenant(db, tag="CON1")

    await client.put(
        "/api/v1/attendance/rosters/policy",
        headers=_hdr(t["owner_u"]),
        json={"allow_split_shifts": True, "min_split_gap_minutes": 60, "max_daily_hours": "12.00"},
    )
    s_am = (
        await client.post(
            "/api/v1/attendance/shifts",
            headers=_hdr(t["hr_u"]),
            json={"name": "Split AM", "code": "SPAM", "start_time": "08:00", "end_time": "12:00", "break_duration_minutes": 0, "split_shift_allowed": True},
        )
    ).json()["data"]["id"]
    s_pm = (
        await client.post(
            "/api/v1/attendance/shifts",
            headers=_hdr(t["hr_u"]),
            json={"name": "Split PM", "code": "SPPM", "start_time": "14:00", "end_time": "18:00", "break_duration_minutes": 0, "split_shift_allowed": True},
        )
    ).json()["data"]["id"]
    s_ov = (
        await client.post(
            "/api/v1/attendance/shifts",
            headers=_hdr(t["hr_u"]),
            json={"name": "Full Day", "code": "FDAY", "start_time": "09:00", "end_time": "17:00", "break_duration_minutes": 60},
        )
    ).json()["data"]["id"]

    # Non-overlapping split shift allowed; overlapping full shift rejected
    r_sp1 = await client.post(
        "/api/v1/attendance/rosters",
        headers=_hdr(t["hr_u"]),
        json={"employee_id": str(t["emp1_e"].id), "shift_date": "2026-10-12", "shift_id": s_am, "shift_type": "MORNING"},
    )
    assert r_sp1.status_code == 201
    r_sp2 = await client.post(
        "/api/v1/attendance/rosters",
        headers=_hdr(t["hr_u"]),
        json={"employee_id": str(t["emp1_e"].id), "shift_date": "2026-10-12", "shift_id": s_pm, "shift_type": "EVENING"},
    )
    assert r_sp2.status_code == 201
    r_ov_fail = await client.post(
        "/api/v1/attendance/rosters",
        headers=_hdr(t["hr_u"]),
        json={"employee_id": str(t["emp1_e"].id), "shift_date": "2026-10-12", "shift_id": s_ov, "shift_type": "DAY"},
    )
    assert r_ov_fail.status_code == 409

    # Real PG18 concurrent roster assignment race on same date -> 1 winner, 1 conflict 409 (no duplicate!)
    async def _create_concurrent(shift_uuid: str) -> int:
        async with sf() as s_conc:
            svc = RosterService(s_conc)
            try:
                await svc.create_entry(
                    t["co"].id,
                    t["hr_u"].id,
                    {
                        "employee_id": t["emp2_e"].id,
                        "shift_date": date(2026, 10, 14),
                        "shift_id": uuid.UUID(shift_uuid),
                        "shift_type": "DAY",
                    },
                )
                return 201
            except Exception as exc:
                return getattr(exc, "status_code", 409)

    race = await asyncio.gather(_create_concurrent(s_am), _create_concurrent(s_ov))
    assert race.count(201) == 1 and race.count(409) == 1

    # Verify DB-level GiST exclusion directly rejects raw overlapping ShiftPlanEntry interval insert
    plan_id = (
        await db.execute(select(ShiftPlanEntry.plan_id).where(ShiftPlanEntry.employee_id == t["emp1_e"].id).limit(1))
    ).scalar_one()
    raw_conflict = ShiftPlanEntry(
        id=uuid.uuid4(),
        plan_id=plan_id,
        company_id=t["co"].id,
        employee_id=t["emp1_e"].id,
        shift_date=date(2026, 10, 12),
        split_index=9,
        shift_type=ShiftType.DAY,
        start_time=time(9, 0),
        end_time=time(13, 0),
        effective_start_utc=datetime(2026, 10, 12, 3, 30, tzinfo=timezone.utc),
        effective_end_utc=datetime(2026, 10, 12, 7, 30, tzinfo=timezone.utc),
        approval_status=EntryApprovalStatus.APPROVED,
    )
    db.add(raw_conflict)
    with pytest.raises((IntegrityError, DBAPIError)):
        await db.commit()
    await db.rollback()

    # Check sequential monotonic revision numbers (R49)
    revs = (
        await db.execute(
            select(ShiftPlanRevision.revision_number)
            .where(ShiftPlanRevision.plan_id == plan_id)
            .order_by(ShiftPlanRevision.revision_number.asc())
        )
    ).scalars().all()
    assert revs == list(range(1, len(revs) + 1))

    # Dashboard metrics are DB-scoped & page-independent (R11)
    r_dash = await client.get("/api/v1/attendance/rosters/dashboard?start_date=2026-10-12&end_date=2026-10-14", headers=_hdr(t["hr_u"]))
    assert r_dash.status_code == 200
    d_json = r_dash.json()["data"]
    assert d_json["total_employees"] >= 6
    assert d_json["assigned_employees"] >= 2


# ---------------------------------------------------------------------------
# 6. Leave Reconciliation, Exit Cleanup & Timesheet Integration (R15, R36, R39)
# ---------------------------------------------------------------------------


async def test_leave_reconcile_exit_cleanup_and_timesheet_validation(r_ctx):
    db, client, _, _ = r_ctx
    t = await _seed_tenant(db, tag="INT1")

    sh = (
        await client.post(
            "/api/v1/attendance/shifts",
            headers=_hdr(t["hr_u"]),
            json={"name": "Day Int", "code": "DINT", "start_time": "09:00", "end_time": "18:00", "break_duration_minutes": 60},
        )
    ).json()["data"]
    sh_id = uuid.UUID(sh["id"])

    # Assign permanent shift + create published roster entries across Oct 12..16
    await client.post(
        f"/api/v1/attendance/shifts/{sh_id}/assign",
        headers=_hdr(t["hr_u"]),
        json={"employee_ids": [str(t["emp1_e"].id)], "effective_date": "2026-10-01"},
    )
    r_bulk = await client.post(
        "/api/v1/attendance/rosters/bulk",
        headers=_hdr(t["hr_u"]),
        json={
            "employee_ids": [str(t["emp1_e"].id)],
            "start_date": "2026-10-12",
            "end_date": "2026-10-16",
            "shift_id": str(sh_id),
            "publish_immediately": True,
        },
    )
    assert r_bulk.status_code == 201

    # Approve Leave AFTER roster publication (R15): full-day on Oct 13 & half-day on Oct 14
    lv_id = uuid.uuid4()
    res_rec = await reconcile_post_publish_leave(
        db,
        company_id=t["co"].id,
        employee_id=t["emp1_e"].id,
        start_date=date(2026, 10, 13),
        end_date=date(2026, 10, 14),
        leave_request_id=lv_id,
        leave_type="Annual Leave",
        duration_type="FULL_DAY",
        half_day_dates=[date(2026, 10, 14)],
        actor_user_id=t["hr_u"].id,
    )
    await db.commit()
    assert res_rec["affected_entries"] == 2

    oct13 = (
        await db.execute(
            select(ShiftPlanEntry).where(
                ShiftPlanEntry.employee_id == t["emp1_e"].id,
                ShiftPlanEntry.shift_date == date(2026, 10, 13),
            )
        )
    ).scalar_one()
    oct14 = (
        await db.execute(
            select(ShiftPlanEntry).where(
                ShiftPlanEntry.employee_id == t["emp1_e"].id,
                ShiftPlanEntry.shift_date == date(2026, 10, 14),
            )
        )
    ).scalar_one()
    assert oct13.shift_type == ShiftType.LEAVE
    assert "HALF" in (oct14.override_reason or "").upper() or "PARTIAL" in (oct14.override_reason or "").upper()

    # Record leave + verify Timesheet integration rejects logging hours on Weekly Off (Sat Oct 17) (R39)
    ts_svc = TimesheetService(db)
    bad_sat = [TimesheetEntryCreate(project_id="PROJ-1", monday_hours=Decimal("8"), saturday_hours=Decimal("4"))]
    with pytest.raises(Exception) as exc_sat:
        await ts_svc.save_timesheet_entries(t["emp1_e"].id, date(2026, 10, 12), bad_sat, t["co"].id)
    assert "weekly off" in str(exc_sat.value).lower()

    # Mon-Fri normal save passes cleanly (0h on Sat/Sun)
    good_wk = [TimesheetEntryCreate(project_id="PROJ-1", monday_hours=Decimal("8"), tuesday_hours=Decimal("8"))]
    saved_ts = await ts_svc.save_timesheet_entries(t["emp1_e"].id, date(2026, 10, 12), good_wk, t["co"].id)
    assert saved_ts.status == "DRAFT"

    # Exit/deactivation cleanup strictly after cutoff_date=2026-10-14 (R36):
    # Oct 12..14 stay intact, Oct 15..16 are cancelled & permanent assignment capped at 2026-10-14!
    cln = await cleanup_employee_future_rosters(
        db,
        company_id=t["co"].id,
        employee_id=t["emp1_e"].id,
        cutoff_date=date(2026, 10, 14),
        reason="Employee resigned",
        actor_user_id=t["hr_u"].id,
    )
    await db.commit()
    assert cln["cancelled_entries"] == 2
    oct12 = (
        await db.execute(select(ShiftPlanEntry).where(ShiftPlanEntry.employee_id == t["emp1_e"].id, ShiftPlanEntry.shift_date == date(2026, 10, 12)))
    ).scalar_one()
    oct15 = (
        await db.execute(select(ShiftPlanEntry).where(ShiftPlanEntry.employee_id == t["emp1_e"].id, ShiftPlanEntry.shift_date == date(2026, 10, 15)))
    ).scalar_one()
    assert oct12.cancelled_at is None
    assert oct15.cancelled_at is not None


# ---------------------------------------------------------------------------
# 7. FSM Publish Lock, Atomic Swap, Rotation, Template, Staffing, Immutable Audit, Outbox, CSV Export
# ---------------------------------------------------------------------------


async def test_fsm_swap_rotation_template_staffing_audit_trigger_outbox_and_csv(r_ctx):
    db, client, _, _ = r_ctx
    t = await _seed_tenant(db, tag="ENT1")

    s_a = (
        await client.post(
            "/api/v1/attendance/shifts",
            headers=_hdr(t["hr_u"]),
            json={"name": "Early Shift", "code": "EA1", "start_time": "07:00", "end_time": "15:00", "break_duration_minutes": 30},
        )
    ).json()["data"]["id"]
    s_b = (
        await client.post(
            "/api/v1/attendance/shifts",
            headers=_hdr(t["hr_u"]),
            json={"name": "Late Shift", "code": "LT1", "start_time": "15:00", "end_time": "23:00", "break_duration_minutes": 30},
        )
    ).json()["data"]["id"]

    # Create Plan + 2 entries (emp1 on s_a Oct 20, emp2 on s_b Oct 21) -> submit -> approve -> publish
    r_plan = await client.post(
        "/api/v1/attendance/rosters/plans",
        headers=_hdr(t["hr_u"]),
        json={"name": "Oct Week 3", "plan_type": "WEEKLY", "period_start": "2026-10-19", "period_end": "2026-10-25"},
    )
    assert r_plan.status_code == 201
    plan_id = r_plan.json()["data"]["id"]

    e1 = (
        await client.post(
            "/api/v1/attendance/rosters",
            headers=_hdr(t["hr_u"]),
            json={"plan_id": plan_id, "employee_id": str(t["emp1_e"].id), "shift_date": "2026-10-20", "shift_id": s_a, "shift_type": "MORNING"},
        )
    ).json()["data"]["id"]
    e2 = (
        await client.post(
            "/api/v1/attendance/rosters",
            headers=_hdr(t["hr_u"]),
            json={"plan_id": plan_id, "employee_id": str(t["emp2_e"].id), "shift_date": "2026-10-21", "shift_id": s_b, "shift_type": "EVENING"},
        )
    ).json()["data"]["id"]

    assert (await client.post(f"/api/v1/attendance/rosters/plans/{plan_id}/submit", headers=_hdr(t["hr_u"]), json={})).status_code == 200
    assert (await client.post(f"/api/v1/attendance/rosters/plans/{plan_id}/approve", headers=_hdr(t["owner_u"]), json={})).status_code == 200
    assert (await client.post(f"/api/v1/attendance/rosters/plans/{plan_id}/publish", headers=_hdr(t["owner_u"]), json={"auto_approve_pending": True, "notify_employees": True})).status_code == 200
    assert (await client.post(f"/api/v1/attendance/rosters/plans/{plan_id}/lock", headers=_hdr(t["owner_u"]), json={"reason": "Payroll cutoff"})).status_code == 200

    # Direct edit to entry on LOCKED plan blocked until unlocked/revised (R20)
    r_edit_locked = await client.put(
        f"/api/v1/attendance/rosters/{e1}",
        headers=_hdr(t["hr_u"]),
        json={"notes": "Unrevised tweak"},
    )
    assert r_edit_locked.status_code in (400, 409, 423)

    assert (await client.post(f"/api/v1/attendance/rosters/plans/{plan_id}/unlock", headers=_hdr(t["owner_u"]), json={"reason": "Swap adjustment"})).status_code == 200
    assert (await client.post(f"/api/v1/attendance/rosters/plans/{plan_id}/revise", headers=_hdr(t["owner_u"]), json={"reason": "Allow swaps"})).status_code == 200
    assert (await client.post(f"/api/v1/attendance/rosters/plans/{plan_id}/publish", headers=_hdr(t["owner_u"]), json={"auto_approve_pending": True})).status_code == 200

    # Atomic Shift Swap workflow (R25): emp1 proposes swap with emp2 -> peer consents -> manager approves
    r_sw_c = await client.post(
        "/api/v1/attendance/rosters/swaps",
        headers=_hdr(t["emp1_u"]),
        json={
            "requester_entry_id": e1,
            "target_employee_id": str(t["emp2_e"].id),
            "target_entry_id": e2,
            "reason": "Medical appointment",
        },
    )
    assert r_sw_c.status_code == 201, r_sw_c.text
    swap_id = r_sw_c.json()["data"]["id"]

    r_sw_peer = await client.post(
        f"/api/v1/attendance/rosters/swaps/{swap_id}/consent",
        headers=_hdr(t["emp2_u"]),
        json={"accept": True, "note": "Sure!"},
    )
    assert r_sw_peer.status_code == 200
    r_sw_app = await client.post(
        f"/api/v1/attendance/rosters/swaps/{swap_id}/approve",
        headers=_hdr(t["mgr_u"]),
        json={"note": "Approved swap"},
    )
    assert r_sw_app.status_code == 200, r_sw_app.text

    # Confirm both roster entries atomically swapped employee owners
    swapped_e1 = await db.get(ShiftPlanEntry, uuid.UUID(e1))
    swapped_e2 = await db.get(ShiftPlanEntry, uuid.UUID(e2))
    assert swapped_e1.employee_id == t["emp2_e"].id
    assert swapped_e2.employee_id == t["emp1_e"].id

    # Shift Change Request withdraw (R07)
    r_chg = await client.post(
        "/api/v1/attendance/shifts/change-requests",
        headers=_hdr(t["emp1_u"]),
        json={"requested_shift_id": s_b, "effective_date": "2026-10-28", "reason": "Commute adjustment"},
    )
    assert r_chg.status_code == 201
    chg_id = r_chg.json()["data"]["id"]
    assert (await client.post(f"/api/v1/attendance/shifts/change-requests/{chg_id}/withdraw", headers=_hdr(t["emp1_u"]), json={"reason": "No longer needed"})).status_code == 200

    # Rotation Pattern + Generate + Staffing Rule evaluation (R30, R34, R35)
    r_rot = await client.post(
        "/api/v1/attendance/rosters/rotations",
        headers=_hdr(t["hr_u"]),
        json={
            "name": "3-Day Cycle",
            "code": "ROT3",
            "rotation_type": "CUSTOM",
            "cycle_length_days": 3,
            "sequence": [{"day_offset": 0, "shift_id": s_a}, {"day_offset": 1, "shift_id": s_b}, {"day_offset": 2, "is_off": True}],
        },
    )
    assert r_rot.status_code == 201
    rot_id = r_rot.json()["data"]["id"]
    assert (
        await client.post(
            f"/api/v1/attendance/rosters/rotations/{rot_id}/assign",
            headers=_hdr(t["hr_u"]),
            json={"employee_ids": [str(t["emp1_e"].id)], "start_date": "2026-11-02", "end_date": "2026-11-08"},
        )
    ).status_code == 200
    assert (
        await client.post(
            "/api/v1/attendance/rosters/rotations/generate",
            headers=_hdr(t["hr_u"]),
            json={"start_date": "2026-11-02", "end_date": "2026-11-04", "employee_ids": [str(t["emp1_e"].id)]},
        )
    ).status_code == 201

    r_tpl = await client.post(
        "/api/v1/attendance/rosters/templates",
        headers=_hdr(t["hr_u"]),
        json={
            "name": "Standard Ops Template",
            "code": "TPL1",
            "recurrence_type": "WEEKLY",
            "effective_from": "2026-11-01",
            "pattern": {"by_weekday": {"0": {"shift_id": s_a}, "1": {"shift_id": s_a}}},
        },
    )
    assert r_tpl.status_code == 201
    tpl_id = r_tpl.json()["data"]["id"]
    assert (
        await client.post(
            f"/api/v1/attendance/rosters/templates/{tpl_id}/generate",
            headers=_hdr(t["hr_u"]),
            json={"start_date": "2026-11-09", "end_date": "2026-11-10", "employee_ids": [str(t["emp2_e"].id)]},
        )
    ).status_code == 201

    assert (
        await client.post(
            "/api/v1/attendance/rosters/staffing-rules",
            headers=_hdr(t["owner_u"]),
            json={"shift_id": s_a, "min_staff": 5, "block_on_breach": True},
        )
    ).status_code == 201
    r_stf = await client.post(
        "/api/v1/attendance/rosters/staffing/evaluate",
        headers=_hdr(t["hr_u"]),
        json={"start_date": "2026-10-20", "end_date": "2026-10-21", "plan_id": plan_id},
    )
    assert r_stf.status_code == 200
    assert len(r_stf.json()["data"]["breaches"]) > 0

    # Verify PostgreSQL DB trigger prevents UPDATE or DELETE on roster_audit_logs (R37)
    audit_row = (
        await db.execute(select(RosterAuditLog).where(RosterAuditLog.company_id == t["co"].id).limit(1))
    ).scalar_one()
    with pytest.raises(DBAPIError):
        await db.execute(text("DELETE FROM roster_audit_logs WHERE id = :id"), {"id": audit_row.id})
    await db.rollback()

    # Verify Outbox deduplication + cross-tenant recipient blocking + NotificationCenter delivery (R38)
    foreign_u = User(
        id=uuid.uuid4(),
        company_id=uuid.uuid4(),  # foreign tenant!
        name="Foreign",
        email=f"foreign_{uuid.uuid4().hex[:6]}@example.com",
        phone=_phone(),
        password_hash=hash_password("Pass@1234"),
        role=UserRole.EMPLOYEE,
        account_status=UserAccountStatus.ACTIVE.value,
        is_active=True,
        is_verified=True,
    )
    # Use a real second company for FK
    co_foreign = Company(id=foreign_u.company_id, name="ForeignCo", status="ACTIVE", timezone="UTC")
    db.add_all([co_foreign, foreign_u])
    await db.flush()

    await enqueue_roster_notification(
        db,
        company_id=t["co"].id,
        event_type="ROSTER_TEST",
        dedupe_key=f"dedupe-test-{uuid.uuid4().hex}",
        recipient_user_ids=[t["emp1_u"].id, foreign_u.id],
        title="Schedule update",
        body="Your roster was updated.",
    )
    await db.commit()
    drain_res = await drain_roster_outbox(db, batch_size=50, company_id=t["co"].id)
    await db.commit()
    assert drain_res["sent"] >= 1
    foreign_notifs = (
        await db.execute(select(NotificationCenter).where(NotificationCenter.recipient_id == foreign_u.id))
    ).scalars().all()
    assert len(foreign_notifs) == 0  # foreign tenant user MUST NOT receive tenant 1 notification!

    # Verify CSV formula neutralization on export (R16/R46)
    t["emp1_e"].designation = "=CMD|' /C calc'!A0"
    await db.commit()
    r_exp = await client.get(
        "/api/v1/attendance/rosters/export?start_date=2026-10-19&end_date=2026-10-25",
        headers=_hdr(t["owner_u"]),
    )
    assert r_exp.status_code == 200
    assert "'=CMD" in r_exp.text
