"""PostgreSQL integration tests for Super Admin user deletion, orphan exclusion, and KPI counts."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import os
import uuid

import pytest
import pytest_asyncio
from dotenv import dotenv_values
from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from fastapi import HTTPException

from app.api import super_admin as sa_api
from app.core.config import settings
from app.core.redis_client import redis_client
from app.db.base import tenant_id_ctx
from app.models.audit_log import AuditLog
from app.models.company import Company
from app.models.employee import Employee
from app.models.manager import Manager
from app.models.refresh_token import RefreshToken
from app.models.user import OFFICIAL_SUPER_ADMIN_EMAIL, User, UserRole
from app.repositories.auth_repository import AuthRepository
from app.repositories.employee_repository import EmployeeRepository
from app.repositories.manager_repository import ManagerRepository
from app.services.employee_service import EmployeeService
from app.services.manager_service import ManagerService


TEST_DB_NAME = os.environ.get("TEST_SUPER_ADMIN_USERS_DB_NAME", "ofc360_public_contact_test")


def _build_test_db_url() -> str:
    env_vals = dotenv_values(".env")
    raw_url = os.environ.get("DATABASE_URL") or env_vals.get("DATABASE_URL") or settings.DATABASE_URL
    parsed = make_url(raw_url)
    assert TEST_DB_NAME != "equnixsphere_prod", "Refusing to run integration tests against production DB."
    return str(parsed.set(database=TEST_DB_NAME).render_as_string(hide_password=False))


@pytest_asyncio.fixture
async def db_session(monkeypatch):
    test_url = _build_test_db_url()
    monkeypatch.setenv("POSTGRES_DB", TEST_DB_NAME)
    monkeypatch.setenv("DATABASE_URL", test_url)

    async def _noop_revoke(*args, **kwargs):
        return True

    async def _noop_invalidate(*args, **kwargs):
        return None

    monkeypatch.setattr(redis_client, "revoke_user_tokens", _noop_revoke)
    import app.middleware.auth as auth_mw
    monkeypatch.setattr(auth_mw, "invalidate_auth_active_cache", _noop_invalidate)

    engine = create_async_engine(test_url, poolclass=NullPool)
    Session = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    token = tenant_id_ctx.set(None)

    created_company_ids: list[uuid.UUID] = []
    created_user_ids: list[uuid.UUID] = []
    try:
        async with Session() as session:
            session._test_company_ids = created_company_ids  # type: ignore[attr-defined]
            session._test_user_ids = created_user_ids  # type: ignore[attr-defined]
            yield session
    finally:
        tenant_id_ctx.set(None)
        async with Session() as cleanup:
            if created_user_ids:
                await cleanup.execute(delete(RefreshToken).where(RefreshToken.user_id.in_(created_user_ids)))
                await cleanup.execute(delete(AuditLog).where(AuditLog.user_id.in_(created_user_ids)))
                await cleanup.execute(delete(Manager).where(Manager.user_id.in_(created_user_ids)))
                await cleanup.execute(delete(Employee).where(Employee.user_id.in_(created_user_ids)))
            if created_company_ids:
                await cleanup.execute(delete(AuditLog).where(AuditLog.company_id.in_(created_company_ids)))
                await cleanup.execute(delete(Manager).where(Manager.company_id.in_(created_company_ids)))
                await cleanup.execute(delete(Employee).where(Employee.company_id.in_(created_company_ids)))
                await cleanup.execute(delete(User).where(User.company_id.in_(created_company_ids)))
                await cleanup.execute(delete(Company).where(Company.id.in_(created_company_ids)))
            if created_user_ids:
                await cleanup.execute(delete(User).where(User.id.in_(created_user_ids)))
            await cleanup.commit()
        tenant_id_ctx.reset(token)
        await engine.dispose()


def _mk_phone() -> str:
    return f"9{uuid.uuid4().int % 10**9:09d}"


def _mk_email(tag: str) -> str:
    return f"{tag}_{uuid.uuid4().hex[:8]}@test-ofc360.invalid"


async def _seed_company(db: AsyncSession, name: str = "DeleteTest Org") -> Company:
    company = Company(
        id=uuid.uuid4(),
        name=name,
        onboarding_completed=True,
        company_profile={"status": "Active", "access_status": "ACTIVE"},
    )
    db.add(company)
    await db.flush()
    db._test_company_ids.append(company.id)  # type: ignore[attr-defined]
    return company


async def _seed_user(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    role: UserRole = UserRole.EMPLOYEE,
    email: str | None = None,
    phone: str | None = None,
    name: str = "Test User",
    is_active: bool = True,
    is_deleted: bool = False,
    account_status: str = "ACTIVE",
) -> User:
    user = User(
        id=uuid.uuid4(),
        company_id=company_id,
        name=name,
        email=email or _mk_email(role.value),
        phone=phone or _mk_phone(),
        password_hash="hashed-password-placeholder",
        role=role,
        is_active=is_active,
        is_verified=True,
        is_deleted=is_deleted,
        account_status=account_status,
    )
    db.add(user)
    await db.flush()
    db._test_user_ids.append(user.id)  # type: ignore[attr-defined]
    return user


async def _seed_employee(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    user_id: uuid.UUID | None,
    email: str,
    phone: str,
    role: str = "employee",
    is_deleted: bool = False,
    is_active: bool = True,
    status: str = "ACTIVE",
) -> Employee:
    emp = Employee(
        id=uuid.uuid4(),
        company_id=company_id,
        user_id=user_id,
        employee_id=f"EMP{uuid.uuid4().hex[:8].upper()}",
        first_name="Test",
        last_name="Employee",
        personal_email=email,
        company_email=email,
        phone=phone,
        department="Engineering",
        designation="Developer",
        role=role,
        employment_type="FULL_TIME",
        status=status,
        joining_date=date.today(),
        is_active=is_active,
        is_deleted=is_deleted,
    )
    db.add(emp)
    await db.flush()
    return emp


async def _seed_manager(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    user_id: uuid.UUID | None,
    email: str,
    phone: str,
    is_deleted: bool = False,
    is_active: bool = True,
    status: str = "ACTIVE",
) -> Manager:
    mgr = Manager(
        id=uuid.uuid4(),
        company_id=company_id,
        user_id=user_id,
        manager_id=f"MGR{uuid.uuid4().hex[:8].upper()}",
        first_name="Test",
        last_name="Manager",
        personal_email=email,
        company_email=email,
        phone=phone,
        department="Engineering",
        designation="Engineering Manager",
        role="manager",
        status=status,
        joining_date=date.today(),
        is_active=is_active,
        is_deleted=is_deleted,
    )
    db.add(mgr)
    await db.flush()
    return mgr


@pytest.mark.asyncio
async def test_super_admin_delete_excludes_user_from_list_counts_and_blocks_reactivation(db_session: AsyncSession):
    company = await _seed_company(db_session)
    emp_email = _mk_email("emp_del")
    emp_phone = _mk_phone()
    target = await _seed_user(db_session, company_id=company.id, role=UserRole.EMPLOYEE, email=emp_email, phone=emp_phone, name="Delete Me")
    emp = await _seed_employee(db_session, company_id=company.id, user_id=target.id, email=emp_email, phone=emp_phone)
    mgr = await _seed_manager(db_session, company_id=company.id, user_id=target.id, email=emp_email, phone=emp_phone)
    deactivated = await _seed_user(
        db_session,
        company_id=company.id,
        role=UserRole.EMPLOYEE,
        name="Just Deactivated",
        is_active=False,
        account_status="DEACTIVATED",
    )
    await _seed_employee(db_session, company_id=company.id, user_id=deactivated.id, email=deactivated.email, phone=deactivated.phone, is_active=False, status="DEACTIVATED")
    rt = RefreshToken(
        id=uuid.uuid4(),
        user_id=target.id,
        token_hash=f"hash_{uuid.uuid4().hex}",
        jti=f"jti_{uuid.uuid4().hex[:16]}",
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
        revoked=False,
    )
    db_session.add(rt)
    await db_session.commit()

    stats_before = await sa_api.get_super_admin_statistics(db=db_session)
    list_before = await sa_api.get_super_admin_users(organization_id=str(company.id), page=1, page_size=50, db=db_session)
    assert {u["id"] for u in list_before} == {str(target.id), str(deactivated.id)}

    res = await sa_api.delete_super_admin_user(str(target.id), db=db_session)
    assert res["success"] is True

    # Reload from DB
    await db_session.refresh(target)
    await db_session.refresh(emp)
    await db_session.refresh(mgr)
    await db_session.refresh(rt)
    assert target.is_deleted is True
    assert target.is_active is False
    assert target.account_status == "DEACTIVATED"
    assert target.email.startswith("del_")
    assert target.email != emp_email
    assert target.token_version >= 2
    assert emp.is_deleted is True
    assert emp.is_active is False
    assert emp.status == "DELETED"
    assert mgr.is_deleted is True
    assert mgr.is_active is False
    assert mgr.status == "DELETED"
    assert rt.revoked is True

    # Excluded from list and counts, while deactivated (non-deleted) remains
    stats_after = await sa_api.get_super_admin_statistics(db=db_session)
    list_after = await sa_api.get_super_admin_users(organization_id=str(company.id), page=1, page_size=50, db=db_session)
    assert {u["id"] for u in list_after} == {str(deactivated.id)}
    assert stats_after["kpis"]["total_users"] == stats_before["kpis"]["total_users"] - 1
    assert stats_after["kpis"]["active_users"] == stats_before["kpis"]["active_users"] - 1
    assert stats_after["kpis"]["total_employees"] == stats_before["kpis"]["total_employees"] - 1
    assert stats_after["kpis"]["total_workforce_managed"] == stats_before["kpis"]["total_workforce_managed"] - 1

    # Organization detail also excludes the deleted user
    org_detail = await sa_api.get_super_admin_organization_detail(str(company.id), db=db_session)
    assert org_detail["stats"]["user_count"] == 1
    assert [u["id"] for u in org_detail["users"]] == [str(deactivated.id)]

    # Audit log keeps the original email
    audit = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.user_id == target.id, AuditLog.action == "SUPER_ADMIN_DELETE_USER")
        )
    ).scalars().first()
    assert audit is not None and emp_email in (audit.details or "")

    # Subsequent reads/mutations/delete return 404
    for fn in (
        lambda: sa_api.get_super_admin_user_detail(str(target.id), db=db_session),
        lambda: sa_api.delete_super_admin_user(str(target.id), db=db_session),
        lambda: sa_api.activate_super_admin_user(str(target.id), db=db_session),
        lambda: sa_api.deactivate_super_admin_user(str(target.id), db=db_session),
        lambda: sa_api.toggle_super_admin_user_status(str(target.id), db=db_session),
        lambda: sa_api.reset_super_admin_user_password(str(target.id), db=db_session),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await fn()
        assert exc_info.value.status_code == 404

    # Organization reactivation must not re-enable deleted users
    await sa_api.super_admin_org_access_reactivate(str(company.id), body={}, db=db_session)
    await db_session.refresh(target)
    await db_session.refresh(deactivated)
    assert target.is_active is False and target.is_deleted is True
    assert deactivated.is_active is True

    # Original email & phone can be re-created after soft-delete
    recreated = await sa_api.create_super_admin_user(
        payload={
            "name": "Reinvited User",
            "email": emp_email,
            "phone": emp_phone,
            "role": "employee",
            "companyId": str(company.id),
            "initial_password": "StrongPassword!123",
        },
        db=db_session,
    )
    db_session._test_user_ids.append(uuid.UUID(recreated["id"]))  # type: ignore[attr-defined]
    assert recreated["email"] == emp_email


@pytest.mark.asyncio
async def test_legacy_orphaned_deleted_profiles_and_deleted_status_are_excluded(db_session: AsyncSession):
    company = await _seed_company(db_session, name="Legacy Orphan Org")
    live_user = await _seed_user(db_session, company_id=company.id, role=UserRole.EMPLOYEE, name="Live User")
    await _seed_employee(db_session, company_id=company.id, user_id=live_user.id, email=live_user.email, phone=live_user.phone)

    deleted_status_user = await _seed_user(
        db_session,
        company_id=company.id,
        role=UserRole.EMPLOYEE,
        name="Status Deleted",
        is_deleted=False,
        account_status="DELETED",
    )
    orphan_emp_user = await _seed_user(
        db_session,
        company_id=company.id,
        role=UserRole.EMPLOYEE,
        name="Orphan Deleted Emp",
        is_deleted=False,
    )
    await _seed_employee(
        db_session,
        company_id=company.id,
        user_id=orphan_emp_user.id,
        email=orphan_emp_user.email,
        phone=orphan_emp_user.phone,
        is_deleted=True,
        is_active=False,
        status="DELETED",
    )
    orphan_mgr_user = await _seed_user(
        db_session,
        company_id=company.id,
        role=UserRole.MANAGER,
        name="Orphan Deleted Mgr",
        is_deleted=False,
    )
    await _seed_manager(
        db_session,
        company_id=company.id,
        user_id=orphan_mgr_user.id,
        email=orphan_mgr_user.email,
        phone=orphan_mgr_user.phone,
        is_deleted=True,
        is_active=False,
        status="DELETED",
    )
    await db_session.commit()

    listed = await sa_api.get_super_admin_users(organization_id=str(company.id), page=1, page_size=50, db=db_session)
    assert [u["id"] for u in listed] == [str(live_user.id)]

    # Verify KPI count excludes all three deleted/orphaned accounts
    non_deleted_count = (
        await db_session.execute(
            select(func.count(User.id)).where(
                User.company_id == company.id,
                *sa_api._non_deleted_user_filter(),
            )
        )
    ).scalar()
    assert non_deleted_count == 1
    assert deleted_status_user.id != live_user.id


@pytest.mark.asyncio
async def test_delete_unlinked_employee_and_manager_soft_delete_matching_user(db_session: AsyncSession, monkeypatch):
    import app.services.leave_authorization as leave_auth

    async def _no_pending_notifs(*args, **kwargs):
        return []

    monkeypatch.setattr(leave_auth, "collect_pending_leave_notifications_on_executive_deactivation", _no_pending_notifs)

    company = await _seed_company(db_session, name="Unlinked Sync Org")
    admin = await _seed_user(db_session, company_id=company.id, role=UserRole.HR_ADMIN, name="Org HR Admin")

    emp_email = _mk_email("unlinked_emp")
    emp_phone = _mk_phone()
    emp_user = await _seed_user(db_session, company_id=company.id, role=UserRole.EMPLOYEE, email=emp_email, phone=emp_phone)
    unlinked_emp = await _seed_employee(db_session, company_id=company.id, user_id=None, email=emp_email, phone=emp_phone)

    mgr_email = _mk_email("unlinked_mgr")
    mgr_phone = _mk_phone()
    mgr_user = await _seed_user(db_session, company_id=company.id, role=UserRole.MANAGER, email=mgr_email, phone=mgr_phone)
    unlinked_mgr = await _seed_manager(db_session, company_id=company.id, user_id=None, email=mgr_email, phone=mgr_phone)
    await db_session.commit()

    emp_service = EmployeeService(
        session=db_session,
        employee_repository=EmployeeRepository(db_session),
        auth_repository=AuthRepository(db_session),
        email_service=None,
    )
    await emp_service.delete_employee(admin.id, company.id, unlinked_emp.id)

    mgr_service = ManagerService(
        session=db_session,
        manager_repository=ManagerRepository(db_session),
        auth_repository=AuthRepository(db_session),
        email_service=None,
    )
    await mgr_service.delete_manager(admin.id, unlinked_mgr.id)

    await db_session.refresh(emp_user)
    await db_session.refresh(mgr_user)
    assert emp_user.is_deleted is True and emp_user.is_active is False and emp_user.account_status == "DEACTIVATED"
    assert mgr_user.is_deleted is True and mgr_user.is_active is False and mgr_user.account_status == "DEACTIVATED"

    listed = await sa_api.get_super_admin_users(organization_id=str(company.id), page=1, page_size=50, db=db_session)
    assert [u["id"] for u in listed] == [str(admin.id)]
