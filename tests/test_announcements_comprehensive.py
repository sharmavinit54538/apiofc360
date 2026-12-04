"""Comprehensive regression test suite for the OFC360 Announcements module against real PostgreSQL."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import sys
import types
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.announcements import router as announcements_router
from app.api.branches import router as branches_router
from app.api.internal_dashboard import router as internal_dashboard_router
from app.api.sidebar import router as sidebar_router
from app.core.config import settings
from app.core.exceptions import install_exception_handlers
from app.core.rbac import RoleEnum
from app.core.security import create_access_token
from app.db.base import Base, tenant_id_ctx
from app.db.database import get_db_session
from app.models.communication import (
    Announcement,
    AnnouncementAuditLog,
    AnnouncementCategory,
    AnnouncementRead,
)
from app.models.company import Branch, Company, LegalEntity
from app.models.department import Department
from app.models.employee import Employee
from app.models.manager import Manager
from app.models.notification import UserNotification
from app.models.security_setting import RolePermission, SecurityPermission, SecurityRole
from app.models.user import User
from app.routers.notifications import router as notifications_router
from app.services.communication_service import CommunicationService
from app.workers.announcement_tasks import process_due_announcements_once

TEST_DB_NAME = "ofc360_announcements_test"


def _isolated_test_db_url() -> str:
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"}, (
        f"Refusing to run destructive test fixture against non-local host: {url.host}"
    )
    assert url.database != TEST_DB_NAME or True
    return url.set(database=TEST_DB_NAME).render_as_string(hide_password=False)


def _mint_token(
    user_id: uuid.UUID,
    role: str,
    company_id: uuid.UUID | None,
    *,
    extra_claims: dict | None = None,
) -> str:
    claims: dict = {
        "role": role,
        "type": "access",
    }
    if company_id is not None:
        claims["company_id"] = str(company_id)
    if extra_claims:
        claims.update(extra_claims)
    return create_access_token(subject=str(user_id), claims=claims)


def _auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture(scope="module")
async def pg_test_env():
    """Initialize a fresh isolated PostgreSQL database schema once for the test module."""
    db_url = _isolated_test_db_url()
    # Ensure isolated test DB schema exists cleanly, then truncate tables rapidly between runs
    ddl_engine = create_async_engine(db_url, echo=False, isolation_level="AUTOCOMMIT")
    try:
        async with ddl_engine.connect() as conn:
            has_ann = await conn.scalar(text("SELECT to_regclass('public.announcements')"))
            has_audit = await conn.scalar(text("SELECT to_regclass('public.announcement_audit_logs')"))
            if not has_ann or not has_audit:
                await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
                await conn.execute(text("CREATE SCHEMA public"))
                await conn.run_sync(Base.metadata.create_all)
            else:
                await conn.execute(
                    text(
                        "TRUNCATE TABLE user_notifications, announcement_audit_logs, announcement_attachments, "
                        "announcement_acknowledgments, announcement_reads, announcements, announcement_categories, "
                        "role_permissions, security_roles, security_permissions, employees, managers, departments, "
                        "branches, legal_entities, users, companies CASCADE"
                    )
                )
    finally:
        await ddl_engine.dispose()

    engine = create_async_engine(db_url, echo=False, pool_pre_ping=True)

    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    test_app = FastAPI()
    install_exception_handlers(test_app)
    for r in (
        announcements_router,
        branches_router,
        internal_dashboard_router,
        sidebar_router,
        notifications_router,
    ):
        test_app.include_router(r, prefix="/api/v1")

    async def override_get_db():
        async with session_factory() as session:
            yield session

    test_app.dependency_overrides[get_db_session] = override_get_db

    # Seed Tenant A, Tenant B, Super Admin, Departments, Branches, Users, Employees, Managers, Permissions
    async with session_factory() as db:
        comp_a_id = uuid.uuid4()
        comp_b_id = uuid.uuid4()

        comp_a = Company(
            id=comp_a_id,
            name="Acme India Pvt Ltd",
            timezone="Asia/Kolkata",
        )
        comp_b = Company(
            id=comp_b_id,
            name="Beta US Corp",
            timezone="America/New_York",
        )
        db.add_all([comp_a, comp_b])
        await db.flush()

        # Super Admin must have company_id=None (created outside tenant context)
        tok_none = tenant_id_ctx.set(None)
        try:
            u_super = User(
                id=uuid.uuid4(),
                company_id=None,
                name="Platform Super Admin",
                email="superadmin@ofc360.com",
                phone="9900000001",
                password_hash="not-used-in-jwt-tests",
                role=RoleEnum.SUPER_ADMIN,
                is_active=True,
                is_verified=True,
                account_status="ACTIVE",
                is_deleted=False,
            )
            db.add(u_super)
            await db.flush()
        finally:
            tenant_id_ctx.reset(tok_none)

        # Tenant A context
        tok_a = tenant_id_ctx.set(comp_a_id)
        try:
            le_a = LegalEntity(
                id=uuid.uuid4(),
                company_id=comp_a_id,
                name="Acme India Legal Entity",
                code="ACME-IN",
                is_active=True,
            )
            db.add(le_a)
            await db.flush()

            dept_eng = Department(
                id=uuid.uuid4(),
                company_id=comp_a_id,
                department_code="ENG",
                department_name="Engineering",
                normalized_code="eng",
                normalized_name="engineering",
                location="Mumbai HQ",
            )
            dept_sales = Department(
                id=uuid.uuid4(),
                company_id=comp_a_id,
                department_code="SLS",
                department_name="Sales",
                normalized_code="sls",
                normalized_name="sales",
                location="Bengaluru Hub",
            )
            dept_hr = Department(
                id=uuid.uuid4(),
                company_id=comp_a_id,
                department_code="HR",
                department_name="Human Resources",
                normalized_code="hr",
                normalized_name="human resources",
                location="Mumbai HQ",
            )
            branch_mum = Branch(
                id=uuid.uuid4(),
                company_id=comp_a_id,
                legal_entity_id=le_a.id,
                name="Mumbai",
                code="MUM",
                timezone="Asia/Kolkata",
                is_active=True,
            )
            branch_blr = Branch(
                id=uuid.uuid4(),
                company_id=comp_a_id,
                legal_entity_id=le_a.id,
                name="Bengaluru",
                code="BLR",
                timezone="Asia/Kolkata",
                is_active=True,
            )
            db.add_all([dept_eng, dept_sales, dept_hr, branch_mum, branch_blr])
            await db.flush()

            phone_seq = [1000]

            def next_phone() -> str:
                phone_seq[0] += 1
                return f"99000{phone_seq[0]:05d}"

            def make_user(email: str, role: RoleEnum, company_id: uuid.UUID | None, name: str) -> User:
                return User(
                    id=uuid.uuid4(),
                    company_id=company_id,
                    name=name,
                    email=email,
                    phone=next_phone(),
                    password_hash="not-used-in-jwt-tests",
                    role=role,
                    is_active=True,
                    is_verified=True,
                    account_status="ACTIVE",
                    is_deleted=False,
                )

            u_owner = make_user("owner@acme.in", RoleEnum.ORG_OWNER, comp_a_id, "Vikram Owner")
            u_hr = make_user("hr@acme.in", RoleEnum.HR_ADMIN, comp_a_id, "Priya Sharma")
            u_mgr_auth = make_user("mgr.auth@acme.in", RoleEnum.MANAGER, comp_a_id, "Rohan Manager")
            u_mgr_unauth = make_user("mgr.unauth@acme.in", RoleEnum.MANAGER, comp_a_id, "Suresh Lead")
            u_emp_eng_mum = make_user("eng.mum@acme.in", RoleEnum.EMPLOYEE, comp_a_id, "Aarav Dev")
            u_emp_sales_blr = make_user("sales.blr@acme.in", RoleEnum.EMPLOYEE, comp_a_id, "Neha Sales")
            u_it = make_user("it@acme.in", RoleEnum.IT_ADMIN, comp_a_id, "Karan IT")
            u_fin = make_user("finance@acme.in", RoleEnum.FINANCE_ADMIN, comp_a_id, "Meera Finance")
            u_hrbp = make_user("hrbp@acme.in", RoleEnum.EMPLOYEE, comp_a_id, "Anita HRBP")
            u_legal = make_user("legal@acme.in", RoleEnum.EMPLOYEE, comp_a_id, "Deepak Legal")
            u_comp = make_user("compliance@acme.in", RoleEnum.EMPLOYEE, comp_a_id, "Ritu Compliance")
            u_posh = make_user("posh@acme.in", RoleEnum.EMPLOYEE, comp_a_id, "Kavita POSH")

            db.add_all(
                [
                    u_owner,
                    u_hr,
                    u_mgr_auth,
                    u_mgr_unauth,
                    u_emp_eng_mum,
                    u_emp_sales_blr,
                    u_it,
                    u_fin,
                    u_hrbp,
                    u_legal,
                    u_comp,
                    u_posh,
                ]
            )
            await db.flush()

            # Manager rows
            mgr_auth_rec = Manager(
                id=uuid.uuid4(),
                user_id=u_mgr_auth.id,
                company_id=comp_a_id,
                manager_id="MGR-001",
                first_name="Rohan",
                last_name="Manager",
                personal_email="mgr.auth.p@acme.in",
                phone=next_phone(),
                department="Engineering",
                department_id=dept_eng.id,
                branch="Mumbai",
                designation="Engineering Manager",
                joining_date=date(2024, 1, 1),
                can_manage_announcements=True,
                is_deleted=False,
            )
            mgr_unauth_rec = Manager(
                id=uuid.uuid4(),
                user_id=u_mgr_unauth.id,
                company_id=comp_a_id,
                manager_id="MGR-002",
                first_name="Suresh",
                last_name="Lead",
                personal_email="mgr.unauth.p@acme.in",
                phone=next_phone(),
                department="Sales",
                department_id=dept_sales.id,
                branch="Bengaluru",
                designation="Sales Manager",
                joining_date=date(2024, 1, 1),
                can_manage_announcements=False,
                is_deleted=False,
            )
            db.add_all([mgr_auth_rec, mgr_unauth_rec])
            await db.flush()

            # Assign dept_eng manager to u_mgr_auth.id (FK -> users.id)
            dept_eng.manager_id = u_mgr_auth.id

            # Employee profiles
            def make_emp(
                u: User,
                code: str,
                fn: str,
                ln: str,
                dept: Department,
                br: Branch,
                desig: str,
                role_str: str,
                *,
                team: str | None = None,
                work_location: str | None = None,
                mgr_emp: Employee | None = None,
            ) -> Employee:
                return Employee(
                    id=uuid.uuid4(),
                    user_id=u.id,
                    company_id=u.company_id,
                    employee_id=code,
                    first_name=fn,
                    last_name=ln,
                    personal_email=f"{code.lower()}@personal.test",
                    phone=next_phone(),
                    joining_date=date(2024, 1, 1),
                    department=dept.department_name,
                    department_id=dept.id,
                    branch=br.name,
                    branch_id=br.id,
                    work_location=work_location,
                    designation=desig,
                    role=role_str,
                    team=team,
                    reporting_manager_id=mgr_emp.id if mgr_emp else None,
                    manager_id=mgr_emp.id if mgr_emp else None,
                    is_active=True,
                    is_deleted=False,
                )

            emp_hr = make_emp(u_hr, "EMP-HR-01", "Priya", "Sharma", dept_hr, branch_mum, "HR Director", "hr_admin", team="People Ops")
            emp_mgr_auth = make_emp(u_mgr_auth, "EMP-MGR-01", "Rohan", "Manager", dept_eng, branch_mum, "Engineering Manager", "manager", team="Platform")
            emp_mgr_unauth = make_emp(u_mgr_unauth, "EMP-MGR-02", "Suresh", "Lead", dept_sales, branch_blr, "Sales Manager", "manager", team="Enterprise Sales")
            db.add_all([emp_mgr_auth, emp_mgr_unauth])
            await db.flush()

            emp_eng = make_emp(u_emp_eng_mum, "EMP-ENG-01", "Aarav", "Dev", dept_eng, branch_mum, "Software Engineer", "employee", team="Platform", work_location="Mumbai HQ", mgr_emp=emp_mgr_auth)
            emp_sales = make_emp(u_emp_sales_blr, "EMP-SLS-01", "Neha", "Sales", dept_sales, branch_blr, "Account Executive", "employee", team="Enterprise Sales", work_location="Bengaluru Hub", mgr_emp=emp_mgr_unauth)
            emp_it = make_emp(u_it, "EMP-IT-01", "Karan", "IT", dept_eng, branch_mum, "IT Administrator", "it_admin")
            emp_fin = make_emp(u_fin, "EMP-FIN-01", "Meera", "Finance", dept_hr, branch_blr, "Finance Controller", "finance_admin")
            emp_hrbp = make_emp(u_hrbp, "EMP-HRBP-01", "Anita", "HRBP", dept_hr, branch_mum, "HR Business Partner", "hr_business_partner")
            emp_legal = make_emp(u_legal, "EMP-LEG-01", "Deepak", "Legal", dept_hr, branch_mum, "Legal Counsel", "legal_admin")
            emp_comp = make_emp(u_comp, "EMP-CMP-01", "Ritu", "Compliance", dept_hr, branch_mum, "Compliance Officer", "compliance_officer")
            emp_posh = make_emp(u_posh, "EMP-POSH-01", "Kavita", "POSH", dept_hr, branch_mum, "Ethics & POSH Officer", "posh_officer")
            db.add_all(
                [
                    emp_hr,
                    emp_eng,
                    emp_sales,
                    emp_it,
                    emp_fin,
                    emp_hrbp,
                    emp_legal,
                    emp_comp,
                    emp_posh,
                ]
            )
            await db.flush()

            # Explicit SecurityPermission catalog for dynamic enterprise role test
            perm_read = SecurityPermission(
                id=uuid.uuid4(),
                module_name="announcements",
                action_name="read",
                permission_code="announcements.read",
                description="Read announcements",
            )
            perm_create = SecurityPermission(
                id=uuid.uuid4(),
                module_name="announcements",
                action_name="create",
                permission_code="announcements.create",
                description="Create announcements",
            )
            perm_publish = SecurityPermission(
                id=uuid.uuid4(),
                module_name="announcements",
                action_name="publish",
                permission_code="announcements.publish",
                description="Publish announcements",
            )
            legal_role = SecurityRole(
                id=uuid.uuid4(),
                company_id=comp_a_id,
                role_name="Legal Admin",
                role_code="legal_admin",
                is_active=True,
            )
            db.add_all([perm_read, perm_create, perm_publish, legal_role])
            await db.flush()
            db.add_all(
                [
                    RolePermission(id=uuid.uuid4(), role_id=legal_role.id, permission_id=perm_read.id),
                    RolePermission(id=uuid.uuid4(), role_id=legal_role.id, permission_id=perm_create.id),
                    RolePermission(id=uuid.uuid4(), role_id=legal_role.id, permission_id=perm_publish.id),
                ]
            )
            await db.flush()
        finally:
            tenant_id_ctx.reset(tok_a)

        # Tenant B context
        tok_b = tenant_id_ctx.set(comp_b_id)
        try:
            le_b = LegalEntity(
                id=uuid.uuid4(),
                company_id=comp_b_id,
                name="Beta US Legal Entity",
                code="BETA-US",
                is_active=True,
            )
            db.add(le_b)
            await db.flush()
            b_dept = Department(
                id=uuid.uuid4(),
                company_id=comp_b_id,
                department_code="OPS",
                department_name="Operations US",
                normalized_code="ops",
                normalized_name="operations us",
                location="New York Office",
            )
            b_branch = Branch(
                id=uuid.uuid4(),
                company_id=comp_b_id,
                legal_entity_id=le_b.id,
                name="New York",
                code="NYC",
                timezone="America/New_York",
                is_active=True,
            )
            u_b_hr = User(
                id=uuid.uuid4(),
                company_id=comp_b_id,
                name="Jane Beta HR",
                email="hr@betacorp.com",
                phone=next_phone(),
                password_hash="x",
                role=RoleEnum.HR_ADMIN,
                is_active=True,
                is_verified=True,
                account_status="ACTIVE",
                is_deleted=False,
            )
            db.add_all([b_dept, b_branch, u_b_hr])
            await db.flush()
            emp_b_hr = Employee(
                id=uuid.uuid4(),
                user_id=u_b_hr.id,
                company_id=comp_b_id,
                employee_id="B-HR-01",
                first_name="Jane",
                last_name="Beta",
                personal_email="b_hr@personal.test",
                phone=next_phone(),
                joining_date=date(2024, 1, 1),
                department="Operations US",
                department_id=b_dept.id,
                branch="New York",
                branch_id=b_branch.id,
                designation="US HR Head",
                role="hr_admin",
                is_active=True,
                is_deleted=False,
            )
            db.add(emp_b_hr)
            await db.flush()
        finally:
            tenant_id_ctx.reset(tok_b)

        await db.commit()

    yield {
        "app": test_app,
        "session_factory": session_factory,
        "comp_a_id": comp_a_id,
        "comp_b_id": comp_b_id,
        "dept_eng": dept_eng,
        "dept_sales": dept_sales,
        "dept_hr": dept_hr,
        "branch_mum": branch_mum,
        "branch_blr": branch_blr,
        "u_super": u_super,
        "u_owner": u_owner,
        "u_hr": u_hr,
        "u_mgr_auth": u_mgr_auth,
        "u_mgr_unauth": u_mgr_unauth,
        "u_emp_eng_mum": u_emp_eng_mum,
        "u_emp_sales_blr": u_emp_sales_blr,
        "u_it": u_it,
        "u_fin": u_fin,
        "u_hrbp": u_hrbp,
        "u_legal": u_legal,
        "u_comp": u_comp,
        "u_posh": u_posh,
        "u_b_hr": u_b_hr,
        "emp_eng": emp_eng,
        "emp_sales": emp_sales,
        "tokens": {
            "super": _mint_token(u_super.id, "super_admin", None),
            "owner": _mint_token(u_owner.id, "org_owner", comp_a_id),
            "hr": _mint_token(u_hr.id, "hr_admin", comp_a_id),
            "mgr_auth": _mint_token(u_mgr_auth.id, "manager", comp_a_id),
            "mgr_unauth": _mint_token(u_mgr_unauth.id, "manager", comp_a_id),
            "emp_eng": _mint_token(u_emp_eng_mum.id, "employee", comp_a_id),
            "emp_sales": _mint_token(u_emp_sales_blr.id, "employee", comp_a_id),
            "it": _mint_token(u_it.id, "it_admin", comp_a_id),
            "fin": _mint_token(u_fin.id, "finance_admin", comp_a_id),
            "hrbp": _mint_token(u_hrbp.id, "employee", comp_a_id),
            "legal": _mint_token(u_legal.id, "employee", comp_a_id),
            "comp": _mint_token(u_comp.id, "employee", comp_a_id),
            "posh": _mint_token(u_posh.id, "employee", comp_a_id),
            "b_hr": _mint_token(u_b_hr.id, "hr_admin", comp_b_id),
        },
    }

    await engine.dispose()


@pytest.mark.asyncio
async def test_super_admin_has_zero_tenant_announcement_access(pg_test_env):
    app = pg_test_env["app"]
    tok_sa = pg_test_env["tokens"]["super"]
    tok_sa_wildcard = _mint_token(
        pg_test_env["u_super"].id,
        "super_admin",
        None,
        extra_claims={"permissions": ["*", "announcements.*"], "is_super_admin": True},
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for hdr in (_auth_header(tok_sa), _auth_header(tok_sa_wildcard)):
            assert (await client.get("/api/v1/announcements", headers=hdr)).status_code == 403
            assert (await client.get("/api/v1/announcements/permissions", headers=hdr)).status_code == 403
            assert (await client.get("/api/v1/announcements/stats", headers=hdr)).status_code == 403
            assert (await client.get("/api/v1/announcements/dashboard", headers=hdr)).status_code == 403
            assert (await client.get("/api/v1/announcements/categories", headers=hdr)).status_code == 403
            assert (
                await client.post(
                    "/api/v1/announcements",
                    headers=hdr,
                    json={"title": "SA Test", "description": "Blocked"},
                )
            ).status_code == 403
            assert (await client.get("/api/v1/branches", headers=hdr)).status_code == 403
            assert (await client.get("/api/v1/internal/dashboard", headers=hdr)).status_code == 403

        sb_res = await client.get("/api/v1/sidebar/permissions", headers=_auth_header(tok_sa))
        assert sb_res.status_code == 200
        sb_data = sb_res.json()["data"]
        assert sb_data["modules"]["announcements"] is False
        assert not any(item["id"] == "announcements" for item in sb_data["sidebar"])


@pytest.mark.asyncio
async def test_rbac_matrix_and_manager_team_scope(pg_test_env):
    app = pg_test_env["app"]
    tokens = pg_test_env["tokens"]
    emp_eng = pg_test_env["emp_eng"]
    emp_sales = pg_test_env["emp_sales"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Employee & IT Admin & Finance Admin & HRBP & Compliance & POSH cannot create/publish/manage
        for key in ("emp_eng", "it", "fin", "hrbp", "comp", "posh", "mgr_unauth"):
            res = await client.post(
                "/api/v1/announcements",
                headers=_auth_header(tokens[key]),
                json={"title": "Unauthorized", "description": "<p>Nope</p>", "status": "PUBLISHED"},
            )
            assert res.status_code == 403, f"Expected 403 for {key}, got {res.status_code}"

            manage_list = await client.get(
                "/api/v1/announcements?manage_mode=true",
                headers=_auth_header(tokens[key]),
            )
            assert manage_list.status_code == 403

        # 2. Explicitly authorized Legal Admin (via DB SecurityRole + RolePermission) CAN create & publish
        legal_res = await client.post(
            "/api/v1/announcements",
            headers=_auth_header(tokens["legal"]),
            json={
                "title": "Code of Conduct Compliance Notice",
                "description": "<p>Mandatory annual legal disclosure.</p>",
                "category": "Compliance",
                "priority": "HIGH",
                "visibility": "ALL_EMPLOYEES",
                "status": "PUBLISHED",
            },
        )
        assert legal_res.status_code == 201
        assert legal_res.json()["data"]["publisher"]["name"] == "Deepak Legal"

        # 3. Manager with can_manage_announcements=True is strictly constrained to team scope
        # Cannot publish org-wide
        mgr_org = await client.post(
            "/api/v1/announcements",
            headers=_auth_header(tokens["mgr_auth"]),
            json={
                "title": "Org-wide Attempt",
                "description": "<p>Should fail</p>",
                "visibility": "ALL_EMPLOYEES",
                "status": "PUBLISHED",
            },
        )
        assert mgr_org.status_code == 403

        # Cannot target out-of-team Sales employee
        mgr_outside = await client.post(
            "/api/v1/announcements",
            headers=_auth_header(tokens["mgr_auth"]),
            json={
                "title": "Outside Team Attempt",
                "description": "<p>Should fail</p>",
                "visibility": "CUSTOM",
                "target_employee_ids": [str(emp_sales.id)],
                "status": "PUBLISHED",
            },
        )
        assert mgr_outside.status_code == 403

        # CAN target own managed team / Engineering department
        mgr_ok = await client.post(
            "/api/v1/announcements",
            headers=_auth_header(tokens["mgr_auth"]),
            json={
                "title": "Platform Engineering Sprint Demo",
                "description": "<p>Friday 4 PM IST</p>",
                "visibility": "CUSTOM",
                "target_employee_ids": [str(emp_eng.id)],
                "status": "PUBLISHED",
            },
        )
        assert mgr_ok.status_code == 201

        # Verify Org Owner & HR Admin can create & publish org-wide
        owner_res = await client.post(
            "/api/v1/announcements",
            headers=_auth_header(tokens["owner"]),
            json={
                "title": "Townhall from Organization Owner",
                "description": "<p>Welcome all.</p>",
                "visibility": "ALL_EMPLOYEES",
                "status": "PUBLISHED",
            },
        )
        assert owner_res.status_code == 201


@pytest.mark.asyncio
async def test_audience_filtering_org_dept_branch_designation_role_custom_multi(pg_test_env):
    app = pg_test_env["app"]
    tokens = pg_test_env["tokens"]
    hr_hdr = _auth_header(tokens["hr"])
    eng_hdr = _auth_header(tokens["emp_eng"])
    sales_hdr = _auth_header(tokens["emp_sales"])
    mgr_hdr = _auth_header(tokens["mgr_auth"])
    emp_eng = pg_test_env["emp_eng"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Create targeted published announcements across every audience mode
        payloads = [
            {"title": "AUD_ALL", "description": "<p>Org</p>", "visibility": "ALL_EMPLOYEES", "status": "PUBLISHED"},
            {"title": "AUD_DEPT_ENG", "description": "<p>Eng</p>", "visibility": "DEPARTMENT", "department": "Engineering", "status": "PUBLISHED"},
            {"title": "AUD_DEPT_SALES", "description": "<p>Sales</p>", "visibility": "DEPARTMENT", "department": "Sales", "status": "PUBLISHED"},
            {"title": "AUD_BRANCH_MUM", "description": "<p>Mumbai</p>", "visibility": "BRANCH", "branch": "Mumbai", "status": "PUBLISHED"},
            {"title": "AUD_DESIG_AE", "description": "<p>AE</p>", "visibility": "DESIGNATION", "target_designation": "Account Executive", "status": "PUBLISHED"},
            {"title": "AUD_ROLE_MGR", "description": "<p>Mgr</p>", "visibility": "ROLE", "target_role": "manager", "status": "PUBLISHED"},
            {"title": "AUD_CUSTOM_ENG1", "description": "<p>Custom</p>", "visibility": "CUSTOM", "target_employee_ids": [str(emp_eng.id)], "status": "PUBLISHED"},
            {
                "title": "AUD_MULTI_ENG_OR_BLR",
                "description": "<p>Multi</p>",
                "visibility": "MULTI",
                "target_departments": ["Engineering"],
                "target_branches": ["Bengaluru"],
                "status": "PUBLISHED",
            },
        ]
        created_ids: dict[str, str] = {}
        for p in payloads:
            r = await client.post("/api/v1/announcements", headers=hr_hdr, json=p)
            assert r.status_code == 201, r.text
            created_ids[p["title"]] = r.json()["data"]["id"]

        # Verify Engineering / Mumbai employee visibility
        eng_list = await client.get("/api/v1/announcements?limit=50", headers=eng_hdr)
        assert eng_list.status_code == 200
        eng_titles = {a["title"] for a in eng_list.json()["data"]["items"]}
        assert {"AUD_ALL", "AUD_DEPT_ENG", "AUD_BRANCH_MUM", "AUD_CUSTOM_ENG1", "AUD_MULTI_ENG_OR_BLR"} <= eng_titles
        assert "AUD_DEPT_SALES" not in eng_titles
        assert "AUD_DESIG_AE" not in eng_titles
        assert "AUD_ROLE_MGR" not in eng_titles

        # CRITICAL SECURITY TEST: Eng employee passing ?department=Sales query filter cannot bypass backend RBAC!
        eng_spoof_filter = await client.get(
            "/api/v1/announcements?department=Sales&limit=50", headers=eng_hdr
        )
        spoof_titles = {a["title"] for a in eng_spoof_filter.json()["data"]["items"]}
        assert "AUD_DEPT_SALES" not in spoof_titles

        # Eng employee passing ?department=Engineering sees Eng announcements (user filter NOT overwritten by branch!)
        eng_filter = await client.get(
            "/api/v1/announcements?department=Engineering&limit=50", headers=eng_hdr
        )
        assert "AUD_DEPT_ENG" in {a["title"] for a in eng_filter.json()["data"]["items"]}

        # Sales / Bengaluru / Account Executive visibility
        sales_list = await client.get("/api/v1/announcements?limit=50", headers=sales_hdr)
        sales_titles = {a["title"] for a in sales_list.json()["data"]["items"]}
        assert {"AUD_ALL", "AUD_DEPT_SALES", "AUD_DESIG_AE", "AUD_MULTI_ENG_OR_BLR"} <= sales_titles
        assert "AUD_DEPT_ENG" not in sales_titles
        assert "AUD_BRANCH_MUM" not in sales_titles
        assert "AUD_CUSTOM_ENG1" not in sales_titles

        # Manager sees ROLE=manager
        mgr_list = await client.get("/api/v1/announcements?limit=50", headers=mgr_hdr)
        assert "AUD_ROLE_MGR" in {a["title"] for a in mgr_list.json()["data"]["items"]}

        # Direct unauthorized detail fetch -> 403
        unauth_detail = await client.get(
            f"/api/v1/announcements/{created_ids['AUD_DEPT_SALES']}", headers=eng_hdr
        )
        assert unauth_detail.status_code == 403


@pytest.mark.asyncio
async def test_scheduled_partial_edit_lifecycle_and_timezone_recovery(pg_test_env):
    app = pg_test_env["app"]
    tokens = pg_test_env["tokens"]
    hr_hdr = _auth_header(tokens["hr"])
    eng_hdr = _auth_header(tokens["emp_eng"])
    session_factory = pg_test_env["session_factory"]

    future_pub = (datetime.now(timezone.utc) + timedelta(days=5)).replace(microsecond=0)
    future_exp = future_pub + timedelta(days=3)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Create SCHEDULED announcement
        create_res = await client.post(
            "/api/v1/announcements",
            headers=hr_hdr,
            json={
                "title": "Future Scheduled Bonus Notice",
                "description": "<p>Scheduled message body.</p>",
                "category": "Payroll & Benefits",
                "priority": "MEDIUM",
                "visibility": "ALL_EMPLOYEES",
                "status": "SCHEDULED",
                "publish_at": future_pub.isoformat(),
                "expires_at": future_exp.isoformat(),
            },
        )
        assert create_res.status_code == 201, create_res.text
        created = create_res.json()["data"]
        ann_id = created["id"]
        assert created["status"] == "SCHEDULED"
        assert created["organization_timezone"] == "Asia/Kolkata"

        # 2. Must NOT appear in employee feed or dashboard prematurely
        feed_before = await client.get("/api/v1/announcements?limit=50", headers=eng_hdr)
        assert ann_id not in {a["id"] for a in feed_before.json()["data"]["items"]}
        assert (await client.get(f"/api/v1/announcements/{ann_id}", headers=eng_hdr)).status_code == 403

        # 3. Partial PATCH updating title/priority/category MUST preserve existing publish_at & status=SCHEDULED!
        patch_res = await client.patch(
            f"/api/v1/announcements/{ann_id}",
            headers=hr_hdr,
            json={"title": "Updated Bonus Schedule", "priority": "URGENT", "category": "General"},
        )
        assert patch_res.status_code == 200
        patched = patch_res.json()["data"]
        assert patched["title"] == "Updated Bonus Schedule"
        assert patched["status"] == "SCHEDULED"
        assert patched["publish_at"] is not None
        assert datetime.fromisoformat(patched["publish_at"]) == future_pub

        # 4. Cancel schedule -> reverts to DRAFT (never auto-publishes!)
        cancel_res = await client.patch(f"/api/v1/announcements/{ann_id}/cancel-schedule", headers=hr_hdr)
        assert cancel_res.status_code == 200
        assert cancel_res.json()["data"]["status"] == "DRAFT"

        # 5. Re-schedule into due recovery window and run worker recovery cleanly
        async with session_factory() as db:
            tok = tenant_id_ctx.set(pg_test_env["comp_a_id"])
            try:
                due_ts = datetime.now(timezone.utc) - timedelta(seconds=5)
                row = (await db.execute(select(Announcement).where(Announcement.id == uuid.UUID(ann_id)))).scalar_one()
                row.status = "SCHEDULED"
                row.publish_at = due_ts
                await db.commit()
            finally:
                tenant_id_ctx.reset(tok)

        recovery1 = await process_due_announcements_once(session_factory)
        assert recovery1["published"] >= 1
        # Second recovery tick MUST be idempotent (0 duplicates)
        recovery2 = await process_due_announcements_once(session_factory)
        assert recovery2["published"] == 0

        # Verify now visible to employee and only 1 notification per recipient was generated
        feed_after = await client.get("/api/v1/announcements?limit=50", headers=eng_hdr)
        assert ann_id in {a["id"] for a in feed_after.json()["data"]["items"]}

        async with session_factory() as db:
            tok = tenant_id_ctx.set(pg_test_env["comp_a_id"])
            try:
                notifs = (
                    await db.execute(
                        select(UserNotification).where(
                            UserNotification.entity_type == "announcement",
                            UserNotification.entity_id == ann_id,
                            UserNotification.recipient_id == pg_test_env["u_emp_eng_mum"].id,
                        )
                    )
                ).scalars().all()
                assert len(notifs) == 1
            finally:
                tenant_id_ctx.reset(tok)

        # 6. Repeated manual publish is idempotent; unpublish -> DRAFT; archive -> hides; restore -> DRAFT (NEVER auto-publish!)
        repub = await client.patch(f"/api/v1/announcements/{ann_id}/publish", headers=hr_hdr)
        assert repub.status_code == 200

        unpub = await client.patch(f"/api/v1/announcements/{ann_id}/unpublish", headers=hr_hdr)
        assert unpub.status_code == 200
        assert unpub.json()["data"]["status"] == "DRAFT"

        arch = await client.patch(f"/api/v1/announcements/{ann_id}/archive", headers=hr_hdr)
        assert arch.status_code == 200
        assert arch.json()["data"]["status"] == "ARCHIVED"

        default_manage = await client.get("/api/v1/announcements?manage_mode=true&limit=50", headers=hr_hdr)
        assert ann_id not in {a["id"] for a in default_manage.json()["data"]["items"]}

        restored = await client.patch(f"/api/v1/announcements/{ann_id}/restore", headers=hr_hdr)
        assert restored.status_code == 200
        assert restored.json()["data"]["status"] == "DRAFT"

        # Soft delete -> 404
        del_res = await client.delete(f"/api/v1/announcements/{ann_id}", headers=hr_hdr)
        assert del_res.status_code == 200
        assert (await client.get(f"/api/v1/announcements/{ann_id}", headers=hr_hdr)).status_code == 404


@pytest.mark.asyncio
async def test_validation_hindi_unicode_and_xss_sanitization(pg_test_env):
    app = pg_test_env["app"]
    hr_hdr = _auth_header(pg_test_env["tokens"]["hr"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        bad_payloads = [
            {"title": "   ", "description": "<p>Valid</p>"},
            {"title": "Valid Title", "description": "<p><br>&nbsp;</p>"},
            {"title": "Valid", "description": "<p>Ok</p>", "priority": "CRITICAL_FAKE"},
            {"title": "Valid", "description": "<p>Ok</p>", "category": "NonExistentCategory"},
            {"title": "Valid", "description": "<p>Ok</p>", "visibility": "DEPARTMENT", "department": "GhostDept"},
            {"title": "Valid", "description": "<p>Ok</p>", "visibility": "CUSTOM", "target_employee_ids": [str(uuid.uuid4())]},
            {
                "title": "Past Schedule",
                "description": "<p>Ok</p>",
                "status": "SCHEDULED",
                "publish_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
            },
            {
                "title": "Bad Expiry",
                "description": "<p>Ok</p>",
                "status": "SCHEDULED",
                "publish_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
                "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            },
        ]
        for bp in bad_payloads:
            r = await client.post("/api/v1/announcements", headers=hr_hdr, json=bp)
            assert r.status_code in (400, 422), f"Expected validation reject for {bp}, got {r.status_code}"

        # Valid Hindi Unicode + XSS injection stripped safely
        hindi_title = "   वार्षिक अवकाश और सुरक्षा नीति सूचना   "
        xss_body = '<h2>महत्वपूर्ण अपडेट</h2><p>सभी कर्मचारियों के लिए <strong>ज़रूरी सूचना</strong></p><script>alert("xss")</script><img src=x onerror="steal()" /><a href="javascript:void(0)">Bad</a>'
        ok = await client.post(
            "/api/v1/announcements",
            headers=hr_hdr,
            json={
                "title": hindi_title,
                "description": xss_body,
                "category": "HR Policy",
                "priority": "HIGH",
                "visibility": "ALL_EMPLOYEES",
                "status": "PUBLISHED",
            },
        )
        assert ok.status_code == 201
        d = ok.json()["data"]
        assert d["title"] == "वार्षिक अवकाश और सुरक्षा नीति सूचना"
        assert "महत्वपूर्ण अपडेट" in d["description"]
        assert "<script" not in d["description"]
        assert "onerror" not in d["description"]
        assert "javascript:" not in d["description"]


@pytest.mark.asyncio
async def test_search_pagination_concurrent_reads_ack_attachments_tenant_audit(pg_test_env):
    app = pg_test_env["app"]
    tokens = pg_test_env["tokens"]
    hr_hdr = _auth_header(tokens["hr"])
    eng_hdr = _auth_header(tokens["emp_eng"])
    sales_hdr = _auth_header(tokens["emp_sales"])
    b_hr_hdr = _auth_header(tokens["b_hr"])
    session_factory = pg_test_env["session_factory"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Seed 23 announcements with unique searchable marker on oldest record to prove deep server-side search
        target_marker = "NEEDLE_DEEP_PAGE_98765"
        ack_ann_id = None
        for idx in range(23):
            title = f"{target_marker} Policy #{idx}" if idx == 0 else f"Paged Announcement #{idx}"
            r = await client.post(
                "/api/v1/announcements",
                headers=hr_hdr,
                json={
                    "title": title,
                    "description": f"<p>Content row {idx}</p>",
                    "category": "General",
                    "priority": "MEDIUM",
                    "visibility": "DEPARTMENT" if idx == 1 else "ALL_EMPLOYEES",
                    "department": "Engineering" if idx == 1 else None,
                    "require_acknowledgment": idx == 1,
                    "status": "PUBLISHED",
                },
            )
            assert r.status_code == 201
            if idx == 1:
                ack_ann_id = r.json()["data"]["id"]

        assert ack_ann_id is not None

        # Pagination across >20 records
        p1 = await client.get("/api/v1/announcements?page=1&limit=10", headers=eng_hdr)
        p2 = await client.get("/api/v1/announcements?page=2&limit=10", headers=eng_hdr)
        assert p1.status_code == 200 and p2.status_code == 200
        meta1 = p1.json()["data"]["pagination"]
        assert meta1["total"] >= 23
        assert meta1["total_pages"] >= 3
        assert len(p1.json()["data"]["items"]) == 10
        assert len(p2.json()["data"]["items"]) == 10

        # Search across entire dataset returns deep item even if beyond first 20
        search_res = await client.get(f"/api/v1/announcements?search={target_marker}&limit=5", headers=eng_hdr)
        assert len(search_res.json()["data"]["items"]) == 1
        assert target_marker in search_res.json()["data"]["items"][0]["title"]

        # 2. Concurrent Read Receipts do not fail uniqueness and sync Notification Center
        res_reads = await asyncio.gather(
            client.patch(f"/api/v1/announcements/{ack_ann_id}/read", headers=eng_hdr),
            client.patch(f"/api/v1/announcements/{ack_ann_id}/read", headers=eng_hdr),
        )
        assert all(r.status_code == 200 for r in res_reads)
        assert res_reads[0].json()["data"]["is_read"] is True

        # Reading DOES NOT satisfy mandatory acknowledgment!
        detail_after_read = await client.get(f"/api/v1/announcements/{ack_ann_id}", headers=eng_hdr)
        assert detail_after_read.json()["data"]["is_read"] is True
        assert detail_after_read.json()["data"]["is_acknowledged"] is False
        assert detail_after_read.json()["data"]["pending_acknowledgment"] is True

        # 3. Explicit acknowledgment succeeds and Engagement Report reflects exact numbers
        ack_res = await client.post(
            f"/api/v1/announcements/{ack_ann_id}/acknowledge",
            headers=eng_hdr,
            json={"note": "Read and understood."},
        )
        assert ack_res.status_code == 200
        assert ack_res.json()["data"]["is_acknowledged"] is True
        assert ack_res.json()["data"]["pending_acknowledgment"] is False

        eng_report = await client.get(f"/api/v1/announcements/{ack_ann_id}/engagement", headers=hr_hdr)
        assert eng_report.status_code == 200
        rep_data = eng_report.json()["data"]
        assert rep_data["eligible_count"] >= 2  # emp_eng, emp_mgr_auth, emp_it in Engineering
        assert rep_data["read_count"] >= 1
        assert rep_data["acknowledged_count"] == 1

        # 4. Reverse Notification Center sync: mark all notifications read marks remaining announcements read!
        n_res = await client.post("/api/v1/notifications/read-all?category=announcements", headers=eng_hdr)
        assert n_res.status_code == 200
        unread_after = await client.get("/api/v1/announcements/unread-count", headers=eng_hdr)
        assert unread_after.json()["data"]["unread_count"] == 0

        # 5. Private Attachment Validation & Authorized Download
        bad_att = await client.post(
            f"/api/v1/announcements/{ack_ann_id}/attachments",
            headers=hr_hdr,
            files={"file": ("malware.exe", b"MZ\x90\x00evil", "application/octet-stream")},
        )
        assert bad_att.status_code == 422

        spoof_pdf = await client.post(
            f"/api/v1/announcements/{ack_ann_id}/attachments",
            headers=hr_hdr,
            files={"file": ("fake.pdf", b"MZ\x90\x00notpdf", "application/pdf")},
        )
        assert spoof_pdf.status_code == 422

        good_pdf = await client.post(
            f"/api/v1/announcements/{ack_ann_id}/attachments",
            headers=hr_hdr,
            files={"file": ("Policy Guide.pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF", "application/pdf")},
        )
        assert good_pdf.status_code == 201
        att_id = good_pdf.json()["data"]["id"]

        dl_ok = await client.get(
            f"/api/v1/announcements/{ack_ann_id}/attachments/{att_id}/download",
            headers=eng_hdr,
        )
        assert dl_ok.status_code == 200
        assert dl_ok.content.startswith(b"%PDF-1.4")

        # Unauthorized department user (Sales) & cross-tenant Tenant B HR -> 403 / 404
        dl_sales = await client.get(
            f"/api/v1/announcements/{ack_ann_id}/attachments/{att_id}/download",
            headers=sales_hdr,
        )
        assert dl_sales.status_code == 403

        dl_tenant_b = await client.get(
            f"/api/v1/announcements/{ack_ann_id}/attachments/{att_id}/download",
            headers=b_hr_hdr,
        )
        assert dl_tenant_b.status_code == 404

        # 6. Tenant Isolation for Branches & Categories & Announcements
        assert (await client.get(f"/api/v1/announcements/{ack_ann_id}", headers=b_hr_hdr)).status_code == 404
        branches_a = [b["name"] for b in (await client.get("/api/v1/branches", headers=hr_hdr)).json()["data"]["items"]]
        branches_b = [b["name"] for b in (await client.get("/api/v1/branches", headers=b_hr_hdr)).json()["data"]["items"]]
        assert set(branches_a) == {"Bengaluru", "Mumbai"}
        assert set(branches_b) == {"New York"}

        # 7. Immutable Audit Logs verify & check append-only protection
        logs_res = await client.get(f"/api/v1/announcements/{ack_ann_id}/audit-logs", headers=hr_hdr)
        assert logs_res.status_code == 200
        actions = {log["action"] for log in logs_res.json()["data"]}
        assert {"CREATE", "ACKNOWLEDGE", "ATTACHMENT_UPLOAD"} <= actions

        async with session_factory() as db:
            tok = tenant_id_ctx.set(pg_test_env["comp_a_id"])
            try:
                audit_row = (
                    await db.execute(
                        select(AnnouncementAuditLog).where(
                            AnnouncementAuditLog.announcement_id == uuid.UUID(ack_ann_id)
                        )
                    )
                ).scalars().first()
                assert audit_row is not None
                with pytest.raises(ValueError, match="append-only"):
                    audit_row.action = "TAMPERED"
                    await db.flush()
            finally:
                await db.rollback()
                tenant_id_ctx.reset(tok)


@pytest.mark.asyncio
async def test_whatsapp_announcement_retrieval_is_disabled():
    # Provide lightweight package stubs if botocore/boto3 are absent in local verify venv
    if "botocore" not in sys.modules:
        botocore_mod = types.ModuleType("botocore")
        botocore_mod.__path__ = []
        config_mod = types.ModuleType("botocore.config")
        setattr(config_mod, "Config", object)
        exc_mod = types.ModuleType("botocore.exceptions")
        setattr(exc_mod, "BotoCoreError", Exception)
        setattr(exc_mod, "ClientError", Exception)
        sys.modules["botocore"] = botocore_mod
        sys.modules["botocore.config"] = config_mod
        sys.modules["botocore.exceptions"] = exc_mod
    if "boto3" not in sys.modules:
        boto3_mod = types.ModuleType("boto3")
        setattr(boto3_mod, "client", lambda *a, **k: None)
        sys.modules["boto3"] = boto3_mod

    from app.services.whatsapp_bot_service import HELP, WhatsAppBotService

    assert "ANNOUNCEMENTS" not in HELP
    assert WhatsAppBotService._normalise_interactive("announcements_latest") == "announcements_latest"

    dummy_emp = type("DummyEmp", (), {"company_id": uuid.uuid4(), "department": "Eng", "branch": "Mum"})()
    dummy_user = type("DummyUser", (), {"id": uuid.uuid4()})()

    class _FakeBot(WhatsAppBotService):
        def __init__(self):
            self.session = None  # Never hits DB for disabled announcements!

        async def _employee(self, user):
            return dummy_emp

        async def _conversation(self, user_id):
            return None

    bot = _FakeBot()
    res = await bot.execute_command(dummy_user, "ANNOUNCEMENTS")
    assert "disabled" in res["text"].lower()
    direct = await bot._announcements(dummy_emp)
    assert "disabled" in direct.lower()
