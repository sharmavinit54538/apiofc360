"""Regression suite for Security Audit API, multi-tenant isolation, query deduplication, and perf fixes."""
from __future__ import annotations

import asyncio
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core import field_encryption
from app.core.security import create_access_token
from app.db.base import Base, tenant_id_ctx
from app.db.database import get_db_session
from app.main import app
from app.models.company import Company
from app.models.employee import Employee
from app.models.payroll import PayrollRun, Payslip
from app.models.payroll_models import (
    ParallelPayrollComparisonReport,
    PayrollCompliance,
    PayrollComplianceAuditLog,
    PayrollOvertimeAuditLog,
    PayrollOvertimeSetting,
    PayrollTaxAuditLog,
    PayrollTaxSetting,
    PayrollTaxSlab,
    PayrollTemplate,
    PayrollTemplateAuditLog,
    ProvisionSlip,
)
from app.models.refresh_token import RefreshToken
from app.models.security_setting import (
    IPWhitelist,
    SecurityAuditLog,
    SecurityPolicy,
    SecurityRole,
)
from app.models.user import User
from app.models.user.role import OFFICIAL_SUPER_ADMIN_EMAIL, RoleEnum


TEST_TABLES = [
    "companies",
    "legal_entities",
    "branches",
    "departments",
    "shifts",
    "users",
    "refresh_tokens",
    "employees",
    "managers",
    "payroll_runs",
    "payroll_periods",
    "payslips",
    "payslip_documents",
    "provision_slips",
    "security_roles",
    "security_permissions",
    "role_permissions",
    "security_policies",
    "ip_whitelist",
    "security_audit_logs",
    "payroll_tax_settings",
    "payroll_tax_slabs",
    "payroll_tax_audit_logs",
    "payroll_overtime_settings",
    "payroll_overtime_audit_logs",
    "payroll_compliance",
    "compliance_challans",
    "payroll_compliance_audit_logs",
    "payroll_templates",
    "payroll_template_audit_logs",
    "payroll_report_exports",
    "parallel_payroll_comparison_reports",
]


@pytest_asyncio.fixture
async def iso_db_factory():
    """Isolated async SQLite database factory per request with FK enforcement."""
    from sqlalchemy.ext.compiler import compiles

    @compiles(JSONB, "sqlite")
    def _jsonb_sqlite(type_, compiler, **kwargs):  # noqa: ARG001
        return "JSON"

    tables = [Base.metadata.tables[name] for name in TEST_TABLES if name in Base.metadata.tables]
    default_restore, index_restore, seen_indexes = [], [], set()
    for table in tables:
        for index in list(table.indexes):
            if index.name in seen_indexes:
                table.indexes.remove(index)
                index_restore.append((table, index))
            else:
                seen_indexes.add(index.name)
        for column in table.columns:
            default = column.server_default
            if default is not None and hasattr(default, "arg") and "::jsonb" in str(default.arg):
                default_restore.append((default, default.arg))
                default.arg = text(re.sub(r"::jsonb", "", str(default.arg)))

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
    finally:
        for default, original in default_restore:
            default.arg = original
        for table, index in index_restore:
            table.indexes.add(index)

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield engine, factory
    await engine.dispose()


async def _seed_user_with_token(
    session: AsyncSession,
    *,
    company_id: uuid.UUID | None,
    email: str,
    role: RoleEnum,
    name: str,
) -> tuple[User, str]:
    user_id = uuid.uuid4()
    family_id = uuid.uuid4()
    user = User(
        id=user_id,
        company_id=company_id,
        name=name,
        email=email,
        phone=f"9{str(user_id.int)[:9]}",
        password_hash="hashed_secret",
        role=role,
        is_active=True,
        is_verified=True,
        account_status="ACTIVE",
        onboarding_completed=True,
        is_deleted=False,
    )
    session.add(user)
    await session.flush()

    rt = RefreshToken(
        id=uuid.uuid4(),
        user_id=user_id,
        family_id=family_id,
        hashed_token=f"rt_{user_id.hex}",
        revoked=False,
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    session.add(rt)
    await session.flush()

    token = create_access_token(
        {
            "sub": str(user_id),
            "company_id": str(company_id) if company_id else None,
            "role": role.value,
            "email": email,
            "sid": str(family_id),
        }
    )
    return user, token


async def _seed_multi_tenant_env(factory):
    async with factory() as session:
        co_a = Company(
            id=uuid.uuid4(),
            name="Alpha Robotics Pvt Ltd",
            company_code="ALPHA01",
            country="India",
            onboarding_completed=True,
        )
        co_b = Company(
            id=uuid.uuid4(),
            name="Beta FinTech Pvt Ltd",
            company_code="BETA02",
            country="India",
            onboarding_completed=True,
        )
        session.add_all([co_a, co_b])
        await session.flush()

        hr_a, token_a = await _seed_user_with_token(
            session,
            company_id=co_a.id,
            email="hr.alpha@alpha.example",
            role=RoleEnum.HR_ADMIN,
            name="HR Alpha",
        )
        hr_b, token_b = await _seed_user_with_token(
            session,
            company_id=co_b.id,
            email="hr.beta@beta.example",
            role=RoleEnum.HR_ADMIN,
            name="HR Beta",
        )
        sa, token_sa = await _seed_user_with_token(
            session,
            company_id=None,
            email=OFFICIAL_SUPER_ADMIN_EMAIL,
            role=RoleEnum.SUPER_ADMIN,
            name="Platform Owner",
        )

        # Employees with encrypted PII to verify list projections never decrypt PII
        emp_a = Employee(
            id=uuid.uuid4(),
            company_id=co_a.id,
            employee_id="ALP-001",
            first_name="Meera",
            last_name="Iyer",
            personal_email="meera.iyer@alpha.example",
            company_email="meera.iyer@alpha.example",
            phone="9876543211",
            department="Engineering",
            designation="Staff Engineer",
            work_location="Bengaluru",
            joining_date=date(2024, 1, 15),
            status="ACTIVE",
            is_active=True,
            is_deleted=False,
            pan_number="ABCDE1234F",
            aadhaar_number="123456789012",
            uan_number="100100100100",
        )
        emp_b = Employee(
            id=uuid.uuid4(),
            company_id=co_b.id,
            employee_id="BET-001",
            first_name="Rohan",
            last_name="Mehta",
            personal_email="rohan.mehta@beta.example",
            company_email="rohan.mehta@beta.example",
            phone="9876543222",
            department="Finance",
            designation="Controller",
            work_location="Mumbai",
            joining_date=date(2024, 2, 1),
            status="ACTIVE",
            is_active=True,
            is_deleted=False,
            pan_number="ZZZZZ9999Z",
        )
        session.add_all([emp_a, emp_b])
        await session.flush()

        run_a = PayrollRun(
            id=uuid.uuid4(),
            company_id=co_a.id,
            period_month=10,
            period_year=2026,
            status="PAID",
            total_employees=1,
            total_gross=Decimal("100000.00"),
            total_deductions=Decimal("10000.00"),
            total_net=Decimal("90000.00"),
        )
        run_b = PayrollRun(
            id=uuid.uuid4(),
            company_id=co_b.id,
            period_month=10,
            period_year=2026,
            status="PAID",
            total_employees=1,
            total_gross=Decimal("200000.00"),
            total_deductions=Decimal("20000.00"),
            total_net=Decimal("180000.00"),
        )
        session.add_all([run_a, run_b])
        await session.flush()

        ps_a = Payslip(
            id=uuid.uuid4(),
            company_id=co_a.id,
            payroll_run_id=run_a.id,
            employee_id=emp_a.id,
            payslip_number="PAY-ALP-202610-001",
            period_month=10,
            period_year=2026,
            total_days_in_month=31,
            paid_days=Decimal("31.0"),
            lop_days=Decimal("0.0"),
            basic=Decimal("60000.00"),
            hra=Decimal("25000.00"),
            special_allowance=Decimal("15000.00"),
            gross_earnings=Decimal("100000.00"),
            employee_pf=Decimal("1800.00"),
            professional_tax=Decimal("200.00"),
            tds=Decimal("8000.00"),
            total_deductions=Decimal("10000.00"),
            net_pay=Decimal("90000.00"),
            gross_base_paise=10000000,
            total_deductions_base_paise=1000000,
            net_base_paise=9000000,
            payment_status="PAID",
            status="GENERATED",
            generated_at=datetime.now(timezone.utc),
            snapshot_json={"large": "snapshot_blob_should_not_be_loaded"},
        )
        ps_b = Payslip(
            id=uuid.uuid4(),
            company_id=co_b.id,
            payroll_run_id=run_b.id,
            employee_id=emp_b.id,
            payslip_number="PAY-BET-202610-001",
            period_month=10,
            period_year=2026,
            total_days_in_month=31,
            paid_days=Decimal("31.0"),
            lop_days=Decimal("0.0"),
            basic=Decimal("120000.00"),
            hra=Decimal("50000.00"),
            special_allowance=Decimal("30000.00"),
            gross_earnings=Decimal("200000.00"),
            employee_pf=Decimal("1800.00"),
            professional_tax=Decimal("200.00"),
            tds=Decimal("18000.00"),
            total_deductions=Decimal("20000.00"),
            net_pay=Decimal("180000.00"),
            gross_base_paise=20000000,
            total_deductions_base_paise=2000000,
            net_base_paise=18000000,
            payment_status="PAID",
            status="GENERATED",
            generated_at=datetime.now(timezone.utc),
        )
        session.add_all([ps_a, ps_b])
        await session.commit()

        return {
            "co_a": co_a,
            "co_b": co_b,
            "hr_a": hr_a,
            "hr_b": hr_b,
            "sa": sa,
            "token_a": token_a,
            "token_b": token_b,
            "token_sa": token_sa,
            "emp_a": emp_a,
            "emp_b": emp_b,
            "ps_a": ps_a,
            "ps_b": ps_b,
        }


@pytest.mark.asyncio
async def test_security_audit_and_multi_tenant_isolation(iso_db_factory):
    engine, factory = iso_db_factory
    env = await _seed_multi_tenant_env(factory)

    async def override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db_session] = override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            h_a = {"Authorization": f"Bearer {env['token_a']}"}
            h_b = {"Authorization": f"Bearer {env['token_b']}"}
            h_sa = {"Authorization": f"Bearer {env['token_sa']}"}

            # 1. Empty audit log returns HTTP 200 with [] (previously 500 AttributeError)
            res_empty = await client.get("/api/v1/payroll/security/audit?limit=10", headers=h_a)
            assert res_empty.status_code == 200, res_empty.text
            assert res_empty.json()["data"] == []

            # Insert unattributed legacy row (company_id=None) + company B log directly
            async with factory() as s:
                s.add_all(
                    [
                        SecurityAuditLog(
                            company_id=None,
                            action="LEGACY_UNATTRIBUTED",
                            actor="legacy@old.local",
                            details="Historical row awaiting reconciliation",
                            reconciliation_needed=True,
                        ),
                        SecurityAuditLog(
                            company_id=env["co_b"].id,
                            action="BETA_ONLY_ACTION",
                            actor=env["hr_b"].email,
                            details="Tenant B secret event",
                        ),
                    ]
                )
                await s.commit()

            # Tenant A still sees [] (neither legacy NULL nor Tenant B)
            res_a_before = await client.get("/api/v1/payroll/security/audit?limit=10", headers=h_a)
            assert res_a_before.status_code == 200
            assert res_a_before.json()["data"] == []

            # Update policy on Tenant A writes tenant-scoped SecurityAuditLog
            upd_a = await client.put(
                "/api/v1/payroll/security/policies",
                json={"min_password_length": 14},
                headers=h_a,
            )
            assert upd_a.status_code == 200, upd_a.text
            assert upd_a.json()["data"]["min_password_length"] == 14

            res_a_after = await client.get("/api/v1/payroll/security/audit?limit=10", headers=h_a)
            assert res_a_after.status_code == 200
            logs_a = res_a_after.json()["data"]
            assert len(logs_a) == 1
            assert logs_a[0]["company_id"] == str(env["co_a"].id)
            assert logs_a[0]["action"] == "SECURITY_POLICY_UPDATE"

            # Tenant B never sees Tenant A's update log
            res_b = await client.get("/api/v1/payroll/security/audit?limit=10", headers=h_b)
            assert res_b.status_code == 200
            logs_b = res_b.json()["data"]
            assert [row["action"] for row in logs_b] == ["BETA_ONLY_ACTION"]

            # 2. Both companies can seed default SecurityRole rows independently (no global role_code clash)
            roles_a = await client.get("/api/v1/payroll/security/roles", headers=h_a)
            roles_b = await client.get("/api/v1/payroll/security/roles", headers=h_b)
            assert roles_a.status_code == 200, roles_a.text
            assert roles_b.status_code == 200, roles_b.text
            assert len(roles_a.json()["data"]) >= 6
            assert len(roles_b.json()["data"]) >= 6

            # 3. Cross-tenant IP whitelist isolation
            ip_a = await client.post(
                "/api/v1/payroll/security/ip-whitelist",
                json={"ip_address_or_range": "10.10.0.0/16", "description": "Alpha Office"},
                headers=h_a,
            )
            assert ip_a.status_code == 201, ip_a.text
            ip_id = ip_a.json()["data"]["id"]
            del_cross = await client.delete(f"/api/v1/payroll/security/ip-whitelist/{ip_id}", headers=h_b)
            assert del_cross.status_code == 404

            # 4. Sibling payroll modules (tax, overtime, compliance, templates) tenant isolation
            tax_a = await client.post(
                "/api/v1/payroll/taxes",
                json={"tax_code": "PF_TENANT", "tax_name": "Alpha PF", "tax_type": "PF", "rate_percent": 12.0},
                headers=h_a,
            )
            assert tax_a.status_code == 201, tax_a.text
            tax_id = tax_a.json()["data"]["id"]
            assert (await client.get(f"/api/v1/payroll/taxes/{tax_id}", headers=h_b)).status_code == 404
            tax_b_same_code = await client.post(
                "/api/v1/payroll/taxes",
                json={"tax_code": "PF_TENANT", "tax_name": "Beta PF", "tax_type": "PF", "rate_percent": 12.0},
                headers=h_b,
            )
            assert tax_b_same_code.status_code == 201, tax_b_same_code.text
            tax_aud_b = await client.get("/api/v1/payroll/taxes/audit-logs", headers=h_b)
            assert tax_aud_b.status_code == 200
            assert all(row["tax_id"] != tax_id for row in tax_aud_b.json()["data"])

            ot_aud_a = await client.get("/api/v1/payroll/overtime/audit-logs", headers=h_a)
            assert ot_aud_a.status_code == 200
            comp_b = await client.get("/api/v1/payroll/compliance/rules", headers=h_b)
            assert comp_b.status_code == 200
            tpl_a = await client.post(
                "/api/v1/payroll/templates",
                json={"name": "Alpha Slip", "category": "PAYSLIP", "body_html": "<div>Alpha</div>"},
                headers=h_a,
            )
            assert tpl_a.status_code == 201, tpl_a.text
            tpl_id = tpl_a.json()["data"]["id"]
            assert (await client.get(f"/api/v1/payroll/templates/{tpl_id}", headers=h_b)).status_code == 404

            # 5. Super Admin strictly blocked (403) from operational tenant endpoints
            for path in (
                "/api/v1/payroll/security/audit?limit=10",
                "/api/v1/payroll/security/roles",
                "/api/v1/payroll/security/policies",
                "/api/v1/payroll/security/ip-whitelist",
                "/api/v1/payroll/admin/payslips?limit=1",
                "/api/v2/payroll/payslips?limit=1",
                "/api/v2/payroll/reports/department_payroll",
                "/api/v1/payroll/taxes",
                "/api/v1/payroll/overtime/settings",
                "/api/v1/payroll/compliance/rules",
                "/api/v1/payroll/templates",
            ):
                sa_res = await client.get(path, headers=h_sa)
                assert sa_res.status_code == 403, f"Expected 403 for Super Admin on {path}, got {sa_res.status_code}"
    finally:
        app.dependency_overrides.pop(get_db_session, None)


@pytest.mark.asyncio
async def test_query_dedup_no_pii_decrypt_and_no_compile_on_event_loop(iso_db_factory):
    engine, factory = iso_db_factory
    env = await _seed_multi_tenant_env(factory)

    executed_sql: list[str] = []

    def _capture_sql(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        executed_sql.append(" ".join(statement.split()).lower())

    event.listen(engine.sync_engine, "before_cursor_execute", _capture_sql)

    async def override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db_session] = override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            h_a = {"Authorization": f"Bearer {env['token_a']}"}

            # Ensure decrypt_value is never invoked on list endpoints and users table is queried <= 1 time
            with patch.object(field_encryption, "decrypt_value", wraps=field_encryption.decrypt_value) as decrypt_spy:
                for endpoint in (
                    "/api/v1/auth/me",
                    "/api/v1/payroll/security/audit?limit=10",
                    "/api/v1/payroll/admin/payslips?limit=1",
                    "/api/v2/payroll/payslips?limit=1",
                    "/api/v2/payroll/reports/department_payroll",
                ):
                    executed_sql.clear()
                    res = await client.get(endpoint, headers=h_a)
                    assert res.status_code == 200, f"{endpoint}: {res.status_code} {res.text}"
                    user_queries = [sql for sql in executed_sql if "from users" in sql]
                    assert len(user_queries) <= 1, f"{endpoint} ran {len(user_queries)} user queries: {user_queries}"

                    if endpoint == "/api/v1/payroll/admin/payslips?limit=1":
                        body = res.json()["data"]
                        assert body["pagination"]["total"] == 1
                        assert len(body["items"]) == 1
                        assert body["items"][0]["employee_code"] == "ALP-001"
                        assert body["items"][0]["company_id"] == str(env["co_a"].id)
                    elif endpoint == "/api/v2/payroll/payslips?limit=1":
                        body = res.json()["data"]
                        assert body["total"] == 1
                        assert len(body["items"]) == 1
                        assert body["items"][0]["employee_code"] == "ALP-001"
                    elif endpoint == "/api/v2/payroll/reports/department_payroll":
                        body = res.json()["data"]
                        assert body["total_records"] == 1
                        assert body["data"][0]["employee_id"] == "ALP-001"

                assert decrypt_spy.call_count == 0, "List/report endpoints must not decrypt sensitive Employee PII columns"

        # Verify tenant enforcement resolves targets without calling Select.get_final_froms()
        from sqlalchemy.sql.selectable import Select

        orig_get_final_froms = Select.get_final_froms
        get_final_froms_calls = 0

        def _spy_final_froms(self, *args, **kwargs):
            nonlocal get_final_froms_calls
            get_final_froms_calls += 1
            return orig_get_final_froms(self, *args, **kwargs)

        tok = tenant_id_ctx.set(env["co_a"].id)
        try:
            with patch.object(Select, "get_final_froms", _spy_final_froms):
                async with factory() as s:
                    rows = (await s.execute(select(Payslip).join(Employee, Payslip.employee_id == Employee.id))).scalars().all()
                    assert len(rows) == 1
                    assert rows[0].company_id == env["co_a"].id
            assert get_final_froms_calls == 0
        finally:
            tenant_id_ctx.reset(tok)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _capture_sql)
        app.dependency_overrides.pop(get_db_session, None)


@pytest.mark.asyncio
async def test_concurrent_requests_isolated_sessions_and_tenants(iso_db_factory):
    _, factory = iso_db_factory
    env = await _seed_multi_tenant_env(factory)

    async def override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db_session] = override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            h_a = {"Authorization": f"Bearer {env['token_a']}"}
            h_b = {"Authorization": f"Bearer {env['token_b']}"}

            responses = await asyncio.gather(
                client.get("/api/v1/payroll/security/audit?limit=10", headers=h_a),
                client.get("/api/v1/payroll/security/audit?limit=10", headers=h_b),
                client.get("/api/v1/payroll/admin/payslips?limit=1", headers=h_a),
                client.get("/api/v1/payroll/admin/payslips?limit=1", headers=h_b),
                client.get("/api/v2/payroll/reports/department_payroll", headers=h_a),
                client.get("/api/v2/payroll/reports/department_payroll", headers=h_b),
                client.get("/api/v1/auth/me", headers=h_a),
                client.get("/api/v1/auth/me", headers=h_b),
            )
            for resp in responses:
                assert resp.status_code == 200, resp.text

            assert responses[2].json()["data"]["items"][0]["employee_code"] == "ALP-001"
            assert responses[3].json()["data"]["items"][0]["employee_code"] == "BET-001"
            assert responses[4].json()["data"]["data"][0]["employee_id"] == "ALP-001"
            assert responses[5].json()["data"]["data"][0]["employee_id"] == "BET-001"
            assert responses[6].json()["data"]["email"] == env["hr_a"].email
            assert responses[7].json()["data"]["email"] == env["hr_b"].email
    finally:
        app.dependency_overrides.pop(get_db_session, None)
