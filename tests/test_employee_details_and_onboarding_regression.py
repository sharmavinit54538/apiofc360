"""Comprehensive PG18 regression tests for Employee Details, Onboarding CTC/Bank Sync, RBAC, Tenant Isolation, Profile APIs, and SQL Query Efficiency."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import event, inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.security import create_access_token, hash_password
from app.db.base import tenant_id_ctx
from app.db.database import get_db_session
from app.main import app as fastapi_app
import app.models  # noqa: F401
from app.attendance.models.attendance import Attendance
from app.models.asset import Asset
from app.models.company import Company
from app.models.document import DocumentCategory
from app.models.employee import Employee
from app.models.employee_bank_account import EmployeeBankAccount
from app.models.employee_document import EmployeeDocument
from app.models.employee_experience import EmployeeExperience
from app.models.employee_onboarding import EmployeeOnboarding
from app.models.employee_tax_info import EmployeeTaxInfo
from app.models.payroll import ReimbursementClaim
from app.models.user import User, UserRole
from app.repositories.auth_repository import AuthRepository
from app.repositories.employee_repository import EmployeeRepository
from app.schemas.employee import EmployeeBankAccountResponse, EmployeeExperienceResponse
from app.services.email_service import get_email_service
from app.services.employee_service import EmployeeService

pytestmark = pytest.mark.asyncio

PG_BIN = Path(r"C:\Program Files\PostgreSQL\18\bin")
KEY_ACTIVE = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"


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
async def pg_cluster():
    """Boot a temporary private PG18 cluster migrated via real Alembic base -> head."""
    if not (PG_BIN / "initdb.exe").exists():
        pytest.skip("PostgreSQL 18 binaries not available")

    port = _free_port()
    tmp_dir = Path(tempfile.mkdtemp(prefix="pg_emp_reg_"))
    pgdata = tmp_dir / "pgdata"
    logfile = tmp_dir / "pg.log"
    db_name = "ofc360_regression_test"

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
        async_url = f"postgresql+asyncpg://postgres:postgres@127.0.0.1:{port}/{db_name}"
        root_dir = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        env["DATABASE_URL"] = async_url
        env["SECRET_KEY"] = "test-secret-key-at-least-32-chars-long"
        env["PYTHONPATH"] = str(root_dir)
        res = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(root_dir),
            env=env,
            text=True,
            capture_output=True,
        )
        assert res.returncode == 0, f"Alembic upgrade failed: {res.stderr}"

        yield {"async_url": async_url}
    finally:
        _pg_ctl(pgdata, ["stop", "-m", "immediate"], check=False)
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest_asyncio.fixture
async def db_ctx(pg_cluster, monkeypatch):
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_KEY", SecretStr(KEY_ACTIVE))
    monkeypatch.setenv("FIELD_ENCRYPTION_KEY", KEY_ACTIVE)

    eng = create_async_engine(pg_cluster["async_url"], poolclass=NullPool)
    sf = async_sessionmaker(eng, expire_on_commit=False, class_=AsyncSession)

    async def _override_get_db():
        async with sf() as session:
            try:
                yield session
            finally:
                tenant_id_ctx.set(None)

    fastapi_app.dependency_overrides[get_db_session] = _override_get_db
    try:
        async with sf() as session:
            yield session, eng
    finally:
        fastapi_app.dependency_overrides.pop(get_db_session, None)
        tenant_id_ctx.set(None)
        await eng.dispose()


async def _make_user(
    session: AsyncSession,
    *,
    company_id: uuid.UUID | None,
    role: UserRole | str,
    name: str,
    email: str | None = None,
) -> User:
    u = User(
        id=uuid.uuid4(),
        company_id=company_id,
        name=name,
        email=email or f"{name.lower().replace(' ', '.')}.{uuid.uuid4().hex[:6]}@example.test",
        phone=f"9{uuid.uuid4().int % 10**9:09d}",
        password_hash=hash_password("StrongPass!123"),
        is_active=True,
        is_verified=True,
        is_deleted=False,
        account_status="ACTIVE",
        role=role,
    )
    session.add(u)
    await session.flush()
    return u


async def _make_employee(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    user: User | None = None,
    first_name: str,
    last_name: str,
    role: str = "employee",
    reporting_manager_id: uuid.UUID | None = None,
    pan_number: str | None = None,
) -> Employee:
    emp = Employee(
        id=uuid.uuid4(),
        company_id=company_id,
        user_id=user.id if user else None,
        employee_id=f"EMP-{uuid.uuid4().hex[:6].upper()}",
        first_name=first_name,
        last_name=last_name,
        personal_email=f"{first_name.lower()}.{uuid.uuid4().hex[:6]}@example.test",
        company_email=f"{first_name.lower()}.work.{uuid.uuid4().hex[:6]}@example.test",
        phone=f"9{uuid.uuid4().int % 10**9:09d}",
        department="Engineering",
        designation="Engineer",
        role=role,
        status="ACTIVE",
        joining_date=date(2025, 1, 15),
        pan_number=pan_number,
        reporting_manager_id=reporting_manager_id,
        manager_id=reporting_manager_id,
    )
    session.add(emp)
    await session.flush()
    return emp


def _auth_headers(
    user: User,
    *,
    role_override: str | None = None,
    permissions: list[str] | None = None,
) -> dict[str, str]:
    role_val = role_override or (user.role.value if hasattr(user.role, "value") else str(user.role))
    claims = {
        "role": role_val,
        "company_id": str(user.company_id) if user.company_id else None,
        "email": user.email,
    }
    if permissions is not None:
        claims["permissions"] = permissions
    tok = create_access_token(subject=str(user.id), claims=claims)
    return {"Authorization": f"Bearer {tok}"}


async def test_employee_details_rbac_hierarchy_and_idor_protection(db_ctx):
    """Covers Bug 1 contract, RBAC matrix, subtree hierarchy, cross-tenant 404, 401, 422."""
    session, _ = db_ctx
    cid_a = uuid.uuid4()
    cid_b = uuid.uuid4()
    session.add_all([Company(id=cid_a, name="Alpha Tech"), Company(id=cid_b, name="Beta Corp")])
    await session.flush()

    hr_a = await _make_user(session, company_id=cid_a, role=UserRole.HR_ADMIN, name="HR A")
    it_a = await _make_user(session, company_id=cid_a, role=UserRole.IT_ADMIN, name="IT A")
    exec_a = await _make_user(session, company_id=cid_a, role=UserRole.EXECUTIVE, name="Exec A")
    vp_u = await _make_user(session, company_id=cid_a, role=UserRole.MANAGER, name="VP Mgr")
    mgr_u = await _make_user(session, company_id=cid_a, role=UserRole.MANAGER, name="Direct Mgr")
    other_mgr_u = await _make_user(session, company_id=cid_a, role=UserRole.MANAGER, name="Unrelated Mgr")
    emp_u = await _make_user(session, company_id=cid_a, role=UserRole.EMPLOYEE, name="Target Emp")
    peer_u = await _make_user(session, company_id=cid_a, role=UserRole.EMPLOYEE, name="Peer Emp")
    hr_b = await _make_user(session, company_id=cid_b, role=UserRole.HR_ADMIN, name="HR B")
    emp_b = await _make_user(session, company_id=cid_b, role=UserRole.EMPLOYEE, name="Emp B")

    vp_emp = await _make_employee(session, company_id=cid_a, user=vp_u, first_name="Vikram", last_name="VP", role="manager")
    mgr_emp = await _make_employee(session, company_id=cid_a, user=mgr_u, first_name="Meera", last_name="Mgr", role="manager", reporting_manager_id=vp_emp.id)
    other_mgr_emp = await _make_employee(session, company_id=cid_a, user=other_mgr_u, first_name="Other", last_name="Mgr", role="manager")
    target_emp = await _make_employee(
        session,
        company_id=cid_a,
        user=emp_u,
        first_name="Aarav",
        last_name="Sharma",
        role="employee",
        reporting_manager_id=mgr_emp.id,
        pan_number="ABCDE1234F",
    )
    await _make_employee(session, company_id=cid_a, user=peer_u, first_name="Peer", last_name="Dev", role="employee", reporting_manager_id=mgr_emp.id)

    session.add(
        EmployeeBankAccount(
            employee_id=target_emp.id,
            bank_name="HDFC Bank",
            account_holder_name="Aarav Sharma",
            account_number="123456789012",
            ifsc_code="HDFC0001234",
            branch="Indiranagar",
            upi_id="aarav@hdfcbank",
            is_primary=True,
        )
    )
    session.add(
        EmployeeOnboarding(
            employee_id=target_emp.id,
            step_name="Personal Information",
            step_order=1,
            is_completed=True,
            status="COMPLETED",
        )
    )
    await session.commit()

    # Service-layer contract check: super_admin blocked & caller_user_id without role blocked
    svc = EmployeeService(
        session=session,
        employee_repository=EmployeeRepository(session),
        auth_repository=AuthRepository(session),
        email_service=get_email_service(),
    )
    with pytest.raises(Exception) as exc_sa:
        await svc.get_employee(target_emp.id, cid_a, caller_user_id=hr_a.id, caller_role="super_admin")
    assert getattr(exc_sa.value, "status_code", None) == 403

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        # 1. Unauthenticated -> 401
        assert (await client.get(f"/api/v1/employees/{target_emp.id}")).status_code == 401

        # 2. Invalid UUID -> 422
        assert (await client.get("/api/v1/employees/not-a-valid-uuid", headers=_auth_headers(hr_a))).status_code == 422

        # 3. Nonexistent employee -> 404
        assert (await client.get(f"/api/v1/employees/{uuid.uuid4()}", headers=_auth_headers(hr_a))).status_code == 404

        # 4. HR Admin -> 200 with full profile + masked PII + bank_accounts
        r_hr = await client.get(f"/api/v1/employees/{target_emp.id}", headers=_auth_headers(hr_a))
        assert r_hr.status_code == 200, r_hr.text
        hr_data = r_hr.json()["data"]
        assert hr_data["id"] == str(target_emp.id)
        assert hr_data["pan_number"] == "ABCDE****F"
        assert hr_data["reporting_manager_name"] == "Meera Mgr"
        assert len(hr_data["bank_accounts"]) == 1
        assert hr_data["bank_accounts"][0]["branch"] == "Indiranagar"
        assert hr_data["bank_accounts"][0]["upi_id"] == "aarav@hdfcbank"

        # 5. Admin ("admin" alias at service layer, "it_admin" & "executive" via HTTP) -> 200 (safe non-PII projection)
        r_it = await client.get(f"/api/v1/employees/{target_emp.id}", headers=_auth_headers(it_a))
        assert r_it.status_code == 200, r_it.text
        assert r_it.json()["data"]["pan_number"] is None
        assert r_it.json()["data"]["bank_accounts"] == []

        admin_alias_res = await svc.get_employee(
            target_emp.id,
            cid_a,
            caller_user_id=hr_a.id,
            caller_role="admin",
        )
        assert admin_alias_res.id == target_emp.id
        assert admin_alias_res.pan_number == "ABCDE****F"

        # Forged JWT role claim must still be rejected by auth identity verification
        assert (
            await client.get(
                f"/api/v1/employees/{target_emp.id}",
                headers=_auth_headers(hr_a, role_override="admin"),
            )
        ).status_code == 401

        r_exec = await client.get(f"/api/v1/employees/{target_emp.id}", headers=_auth_headers(exec_a))
        assert r_exec.status_code == 200
        assert r_exec.json()["data"]["pan_number"] is None

        # 6. Authorized direct & skip-level manager -> 200 (non-PII projection)
        r_mgr = await client.get(f"/api/v1/employees/{target_emp.id}", headers=_auth_headers(mgr_u))
        assert r_mgr.status_code == 200, r_mgr.text
        assert r_mgr.json()["data"]["pan_number"] is None
        assert r_mgr.json()["data"]["bank_accounts"] == []

        r_vp = await client.get(f"/api/v1/employees/{target_emp.id}", headers=_auth_headers(vp_u))
        assert r_vp.status_code == 200, r_vp.text

        # 7. Unauthorized manager -> 403
        r_other_mgr = await client.get(f"/api/v1/employees/{target_emp.id}", headers=_auth_headers(other_mgr_u))
        assert r_other_mgr.status_code == 403

        # 8. Employee self-access -> 200 (sees own masked PAN & bank account)
        r_self = await client.get(f"/api/v1/employees/{target_emp.id}", headers=_auth_headers(emp_u))
        assert r_self.status_code == 200, r_self.text
        assert r_self.json()["data"]["pan_number"] == "ABCDE****F"
        assert len(r_self.json()["data"]["bank_accounts"]) == 1

        # 9. Unauthorized employee viewing another employee -> 403
        r_peer = await client.get(f"/api/v1/employees/{target_emp.id}", headers=_auth_headers(peer_u))
        assert r_peer.status_code == 403

        # 10. Cross-tenant access -> 404 (prevents UUID oracle/IDOR across tenants)
        assert (await client.get(f"/api/v1/employees/{target_emp.id}", headers=_auth_headers(hr_b))).status_code == 404
        assert (await client.get(f"/api/v1/employees/{target_emp.id}", headers=_auth_headers(emp_b))).status_code == 404

        # 11. Onboarding-status endpoint RBAC consistency
        assert (await client.get(f"/api/v1/employees/{target_emp.id}/onboarding-status", headers=_auth_headers(hr_a))).status_code == 200
        assert (await client.get(f"/api/v1/employees/{target_emp.id}/onboarding-status", headers=_auth_headers(mgr_u))).status_code == 200
        assert (await client.get(f"/api/v1/employees/{target_emp.id}/onboarding-status", headers=_auth_headers(emp_u))).status_code == 200
        assert (await client.get(f"/api/v1/employees/{target_emp.id}/onboarding-status", headers=_auth_headers(other_mgr_u))).status_code == 403
        assert (await client.get(f"/api/v1/employees/{target_emp.id}/onboarding-status", headers=_auth_headers(peer_u))).status_code == 403
        assert (await client.get(f"/api/v1/employees/{target_emp.id}/onboarding-status", headers=_auth_headers(hr_b))).status_code == 404


async def test_onboarding_experience_ctc_null_zero_multiple_and_bank_roundtrip(db_ctx):
    """Covers Bug 2: Experience CTC (valid, null, zero, multiple), bank fields, step updates, RBAC, tenant isolation."""
    session, _ = db_ctx
    cid_a = uuid.uuid4()
    cid_b = uuid.uuid4()
    session.add_all([Company(id=cid_a, name="Onboard Co A"), Company(id=cid_b, name="Onboard Co B")])
    await session.flush()

    hr_a = await _make_user(session, company_id=cid_a, role=UserRole.HR_ADMIN, name="Onb HR A")
    hr_b = await _make_user(session, company_id=cid_b, role=UserRole.HR_ADMIN, name="Onb HR B")
    emp_with_u = await _make_user(session, company_id=cid_a, role=UserRole.EMPLOYEE, name="Exp Emp")
    emp_empty_u = await _make_user(session, company_id=cid_a, role=UserRole.EMPLOYEE, name="Fresher Emp")

    emp_with = await _make_employee(session, company_id=cid_a, user=emp_with_u, first_name="Riya", last_name="Kapoor")
    emp_empty = await _make_employee(session, company_id=cid_a, user=emp_empty_u, first_name="Fresh", last_name="Grad")

    session.add_all([
        EmployeeExperience(
            employee_id=emp_with.id,
            company_name="PrevCorp",
            designation="Senior Dev",
            employment_type="FULL_TIME",
            start_date=date(2022, 1, 1),
            end_date=date(2024, 1, 1),
            ctc=Decimal("1250000.50"),
            manager_name="Amit Sen",
            reason_for_leaving="Growth",
            experience_certificate_url="https://cdn.test/exp1.pdf",
            relieving_letter_url="https://cdn.test/rel1.pdf",
            salary_slip_url="https://cdn.test/sal1.pdf",
        ),
        EmployeeExperience(
            employee_id=emp_with.id,
            company_name="UnpaidInternCo",
            designation="Intern",
            employment_type="INTERNSHIP",
            start_date=date(2021, 5, 1),
            end_date=date(2021, 8, 1),
            ctc=Decimal("0.00"),
        ),
        EmployeeExperience(
            employee_id=emp_with.id,
            company_name="StealthCo",
            designation="Contributor",
            start_date=date(2020, 1, 1),
            end_date=date(2020, 12, 31),
            ctc=None,
        ),
        EmployeeBankAccount(
            employee_id=emp_with.id,
            bank_name="ICICI Bank",
            account_holder_name="Riya Kapoor",
            account_number="998877665544",
            ifsc_code="ICIC0000001",
            branch="Koramangala",
            upi_id="riya@icici",
            cancelled_cheque_url="https://cdn.test/chq.png",
            passbook_url="https://cdn.test/pass.pdf",
            is_primary=True,
        ),
        EmployeeTaxInfo(
            employee_id=emp_with.id,
            tax_regime="NEW",
            professional_tax=Decimal("0.00"),
            nominee_name="Suresh Kapoor",
            nominee_relation="Father",
        ),
    ])
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        # 1. With experience records (valid, zero, null CTC + bank + zero professional_tax)
        r_ok = await client.get(f"/api/v1/admin/employee-onboarding/{emp_with.id}", headers=_auth_headers(hr_a))
        assert r_ok.status_code == 200, r_ok.text
        data = r_ok.json()["data"]
        exps = {e["company_name"]: e for e in data["experience"]}
        assert len(exps) == 3
        assert exps["PrevCorp"]["ctc"] == 1250000.5
        assert exps["PrevCorp"]["manager_name"] == "Amit Sen"
        assert exps["PrevCorp"]["reason_for_leaving"] == "Growth"
        assert exps["PrevCorp"]["experience_certificate_url"] == "https://cdn.test/exp1.pdf"
        assert exps["PrevCorp"]["relieving_letter_url"] == "https://cdn.test/rel1.pdf"
        assert exps["PrevCorp"]["salary_slip_url"] == "https://cdn.test/sal1.pdf"
        assert exps["UnpaidInternCo"]["ctc"] == 0.0  # Zero must NOT collapse to None!
        assert exps["StealthCo"]["ctc"] is None
        assert data["bank"]["branch"] == "Koramangala"
        assert data["bank"]["upi_id"] == "riya@icici"
        assert data["bank"]["cancelled_cheque_url"] == "https://cdn.test/chq.png"
        assert data["bank"]["passbook_url"] == "https://cdn.test/pass.pdf"
        assert data["tax_payroll"]["professional_tax"] == 0.0
        assert isinstance(data["status"]["completion_percentage"], float)

        # 2. Without experience records
        r_empty = await client.get(f"/api/v1/admin/employee-onboarding/{emp_empty.id}", headers=_auth_headers(hr_a))
        assert r_empty.status_code == 200, r_empty.text
        assert r_empty.json()["data"]["experience"] == []

        # 3. Update onboarding step 5 (experience) and step 6 (bank) via wizard endpoints
        r_step5 = await client.put(
            "/api/v1/employee-onboarding/step/5",
            headers=_auth_headers(emp_empty_u),
            json={
                "experience_records": [
                    {
                        "company_name": "UpdatedTech",
                        "designation": "SDE-1",
                        "start_date": "2023-01-01",
                        "end_date": "2024-06-01",
                        "ctc": 950000.25,
                        "manager_name": "Lead Dev",
                    },
                    {
                        "company_name": "ZeroVolOrg",
                        "designation": "Volunteer",
                        "start_date": "2022-01-01",
                        "end_date": "2022-06-01",
                        "ctc": 0,
                    },
                    {
                        "company_name": "NullCtcOrg",
                        "designation": "Trainee",
                        "start_date": "2021-01-01",
                        "end_date": "2021-06-01",
                        "ctc": None,
                    },
                ]
            },
        )
        assert r_step5.status_code == 200, r_step5.text

        # Negative CTC rejected cleanly -> 422
        r_neg = await client.put(
            "/api/v1/employee-onboarding/step/5",
            headers=_auth_headers(emp_empty_u),
            json={
                "experience_records": [
                    {
                        "company_name": "BadCo",
                        "designation": "Dev",
                        "start_date": "2022-01-01",
                        "ctc": -100,
                    }
                ]
            },
        )
        assert r_neg.status_code == 422

        r_step6 = await client.put(
            "/api/v1/employee-onboarding/step/6",
            headers=_auth_headers(emp_empty_u),
            json={
                "bank_name": "SBI",
                "account_holder_name": "Fresh Grad",
                "account_number": "112233445566",
                "ifsc_code": "SBIN0000123",
                "branch": "MG Road",
                "upi_id": "grad@sbi",
                "cancelled_cheque_url": "https://cdn.test/sbi_chq.png",
                "passbook_url": "https://cdn.test/sbi_pass.pdf",
            },
        )
        assert r_step6.status_code == 200, r_step6.text

        # Read back persisted changes via both admin & self progress endpoints
        r_updated = await client.get(f"/api/v1/admin/employee-onboarding/{emp_empty.id}", headers=_auth_headers(hr_a))
        assert r_updated.status_code == 200, r_updated.text
        upd_exps = {e["company_name"]: e for e in r_updated.json()["data"]["experience"]}
        assert upd_exps["UpdatedTech"]["ctc"] == 950000.25
        assert upd_exps["UpdatedTech"]["manager_name"] == "Lead Dev"
        assert upd_exps["ZeroVolOrg"]["ctc"] == 0.0
        assert upd_exps["NullCtcOrg"]["ctc"] is None
        assert r_updated.json()["data"]["bank"]["branch"] == "MG Road"
        assert r_updated.json()["data"]["bank"]["upi_id"] == "grad@sbi"

        r_self_prog = await client.get("/api/v1/employee-onboarding/progress", headers=_auth_headers(emp_empty_u))
        assert r_self_prog.status_code == 200, r_self_prog.text
        assert len(r_self_prog.json()["data"]["experience"]) == 3

        # 4. Schema validation on ORM rows
        orm_emp = await EmployeeRepository(session).get_by_id(emp_with.id, company_id=cid_a)
        assert orm_emp is not None
        for exp_orm in orm_emp.experience:
            validated_exp = EmployeeExperienceResponse.model_validate(exp_orm)
            if validated_exp.company_name == "UnpaidInternCo":
                assert validated_exp.ctc == Decimal("0.00")
        for bank_orm in orm_emp.bank_accounts:
            validated_bank = EmployeeBankAccountResponse.model_validate(bank_orm)
            assert validated_bank.branch == "Koramangala"

        # 5. Cross-tenant & Unauthorized Role & Unauthenticated checks
        assert (await client.get(f"/api/v1/admin/employee-onboarding/{emp_with.id}", headers=_auth_headers(hr_b))).status_code == 404
        assert (await client.get(f"/api/v1/admin/employee-onboarding/{emp_with.id}", headers=_auth_headers(emp_with_u))).status_code == 403
        assert (await client.get(f"/api/v1/admin/employee-onboarding/{emp_with.id}")).status_code == 401


async def test_profile_integration_endpoints_and_no_duplicate_tenant_predicates(db_ctx):
    """Verifies all 8 Employee Profile APIs return isolated real DB rows without duplicate company_id WHERE filters."""
    session, eng = db_ctx
    cid_a = uuid.uuid4()
    cid_b = uuid.uuid4()
    session.add_all([Company(id=cid_a, name="Profile Co A"), Company(id=cid_b, name="Profile Co B")])
    await session.flush()

    hr_a = await _make_user(session, company_id=cid_a, role=UserRole.HR_ADMIN, name="Prof HR A")
    hr_b = await _make_user(session, company_id=cid_b, role=UserRole.HR_ADMIN, name="Prof HR B")
    emp1 = await _make_employee(session, company_id=cid_a, first_name="Neha", last_name="Roy")
    emp2 = await _make_employee(session, company_id=cid_a, first_name="Rohan", last_name="Das")

    cat = DocumentCategory(id=uuid.uuid4(), name="Profile Docs", code=f"PD_{uuid.uuid4().hex[:6]}", is_company=False)
    session.add(cat)
    await session.flush()

    session.add_all([
        ReimbursementClaim(
            id=uuid.uuid4(), company_id=cid_a, employee_id=emp1.id, category="TRAVEL",
            amount=Decimal("500.00"), currency="INR", description="Neha Flight",
            claim_date=date(2026, 11, 1), status="SUBMITTED", payout_mode="STANDALONE",
        ),
        ReimbursementClaim(
            id=uuid.uuid4(), company_id=cid_a, employee_id=emp2.id, category="TRAVEL",
            amount=Decimal("900.00"), currency="INR", description="Rohan Cab",
            claim_date=date(2026, 11, 2), status="SUBMITTED", payout_mode="STANDALONE",
        ),
        Asset(id=uuid.uuid4(), company_id=cid_a, tag=f"AST-{uuid.uuid4().hex[:6]}", name="MacBook Pro", category="laptop", status="assigned", employee_id=emp1.id),
        Asset(id=uuid.uuid4(), company_id=cid_a, tag=f"AST-{uuid.uuid4().hex[:6]}", name="Monitor", category="monitor", status="assigned", employee_id=emp2.id),
        Attendance(id=uuid.uuid4(), company_id=cid_a, employee_id=emp1.id, date=date(2026, 11, 10), status="PRESENT"),
        EmployeeDocument(
            id=uuid.uuid4(), employee_id=emp1.id, category_id=cat.id, title="Neha Offer",
            document_type="OFFER", file_path="/tmp/o.pdf", file_name="o.pdf",
            file_size=128, status="VERIFIED", is_verified=True, visibility="PRIVATE",
            ocr_status="NOT_STARTED", uploaded_by=hr_a.id,
        ),
    ])
    await session.commit()

    captured_sql: list[str] = []

    def _cap(conn, cursor, stmt, params, ctx, em):
        captured_sql.append(" ".join(stmt.split()))

    hdrs_a = _auth_headers(hr_a, permissions=["expenses:read"])
    hdrs_b = _auth_headers(hr_b, permissions=["expenses:read"])

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        # Warm auth cache before capturing SQL
        await client.get(f"/api/v1/employees/{emp1.id}", headers=hdrs_a)

        event.listen(eng.sync_engine, "before_cursor_execute", _cap)
        try:
            r_emp = await client.get(f"/api/v1/employees/{emp1.id}", headers=hdrs_a)
            r_ob = await client.get(f"/api/v1/admin/employee-onboarding/{emp1.id}", headers=hdrs_a)
            r_comp = await client.get(f"/api/v2/payroll/employees/{emp1.id}/compensation", headers=hdrs_a)
            r_exp = await client.get(f"/api/v1/expenses?employee_id={emp1.id}&limit=20", headers=hdrs_a)
            r_hier = await client.get(f"/api/v1/hierarchy/{emp1.id}", headers=hdrs_a)
            r_assets = await client.get(f"/api/v1/assets?page=1&limit=20&employee_id={emp1.id}", headers=hdrs_a)
            r_att = await client.get(f"/api/v1/attendance/records?employee_id={emp1.id}&limit=20", headers=hdrs_a)
            r_docs = await client.get(f"/api/v1/documents/employees?employee_id={emp1.id}&limit=20", headers=hdrs_a)
        finally:
            event.remove(eng.sync_engine, "before_cursor_execute", _cap)

        assert all(r.status_code == 200 for r in (r_emp, r_ob, r_comp, r_exp, r_hier, r_assets, r_att, r_docs))
        assert [x["description"] for x in r_exp.json()["data"]["items"]] == ["Neha Flight"]
        assert [x["name"] for x in r_assets.json()["data"]["items"]] == ["MacBook Pro"]
        assert r_att.json()["data"]["total"] == 1
        assert [x["title"] for x in r_docs.json()["data"]] == ["Neha Offer"]

        # Verify NO duplicate assets.company_id predicate in assets SQL
        asset_sql = [s for s in captured_sql if "FROM assets" in s]
        assert asset_sql, "Expected assets query to be captured"
        for q in asset_sql:
            assert q.count("assets.company_id =") <= 1, f"Duplicate tenant predicate in: {q}"

        # Cross-tenant isolation across remaining profile endpoints
        assert (await client.get(f"/api/v2/payroll/employees/{emp1.id}/compensation", headers=hdrs_b)).status_code == 404
        assert (await client.get(f"/api/v1/hierarchy/{emp1.id}", headers=hdrs_b)).status_code == 404
        assert (await client.get(f"/api/v1/expenses?employee_id={emp1.id}", headers=hdrs_b)).json()["data"]["items"] == []
        assert (await client.get(f"/api/v1/assets?employee_id={emp1.id}", headers=hdrs_b)).json()["data"]["items"] == []
        assert (await client.get(f"/api/v1/attendance/records?employee_id={emp1.id}", headers=hdrs_b)).json()["data"]["items"] == []
        assert (await client.get(f"/api/v1/documents/employees?employee_id={emp1.id}", headers=hdrs_b)).json()["data"] == []

        # Schema inspection confirms restored experience & bank columns exist cleanly
        def _inspect_cols(sync_conn):
            insp = inspect(sync_conn)
            exp_cols = {c["name"] for c in insp.get_columns("employee_experience")}
            bank_cols = {c["name"] for c in insp.get_columns("employee_bank_accounts")}
            return exp_cols, bank_cols

        async with eng.connect() as conn:
            exp_cols, bank_cols = await conn.run_sync(_inspect_cols)
        assert {"ctc", "manager_name", "reason_for_leaving", "experience_certificate_url", "relieving_letter_url", "salary_slip_url"} <= exp_cols
        assert {"branch", "upi_id", "cancelled_cheque_url", "passbook_url"} <= bank_cols
