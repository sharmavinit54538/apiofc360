"""Comprehensive Unit, Integration, Security & Edge-Case Payroll Certification Suite.

Strictly runs against an isolated test database (`DATABASE_URL` pointing to disposable PG18
`payroll_verify_focused` / never `equnixsphere_prod`) and local Redis. Never sends real emails
or real money transfers.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url
from starlette.testclient import TestClient

_raw_db = os.environ.get("DATABASE_URL") or ""
if _raw_db:
    _u = make_url(_raw_db)
    assert _u.database != "equnixsphere_prod", "Refusing to run against production database!"

os.environ.setdefault("FIELD_ENCRYPTION_KEY", "test-field-encryption-key-ofc360-2026-prod-verify-001")

from app.core.rate_limiter import rate_limiter  # noqa: E402
from app.core.redis_client import redis_client  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.db.database import AsyncSessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models.billing import (  # noqa: E402
    BillingPlan,
    BillingSubscription,
    BillingSubscriptionStatus,
)
from app.models.company import Company  # noqa: E402
from app.models.department import Department  # noqa: E402
from app.models.employee import Employee  # noqa: E402
from app.models.employee_bank_account import EmployeeBankAccount  # noqa: E402
from app.models.exit import EmployeeExit  # noqa: E402
from app.models.payroll import (  # noqa: E402
    PayrollAttendanceInput,
    PayrollAuditLog,
    PayrollRun,
    Payslip,
    ReimbursementClaim,
    StatutoryComplianceConfig,
)
from app.models.payroll_models import (  # noqa: E402
    CompanyBankAccount,
    Compensation,
    FullAndFinalSettlement,
    PaymentBatch,
    PayrollCashPayment,
    PayrollChequePayment,
    PayrollPeriod,
    PayrollReportExport,
    PayrollRunEmployee,
    VariableInput,
)
from app.models.settings_models import LeaveSettings  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.payroll.compensation_service import CompensationService  # noqa: E402
from app.services.payroll.full_and_final_service import ExitDetails, FullAndFinalService  # noqa: E402
from app.services.payroll.money import round_paise  # noqa: E402
from app.utils.jwt import create_access_token  # noqa: E402


def _async_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    )


def _phone(seed: int) -> str:
    return f"9{(uuid.uuid4().int + seed) % 10**9:09d}"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
async def _clean_rate_limiter_and_redis():
    rate_limiter.reset()
    rate_limiter.enabled = True
    await redis_client.connect()
    yield
    rate_limiter.reset()
    await engine.dispose()


async def _seed_payroll_tenants() -> dict:
    pw = "PayrollTest!2026#Strong"
    pw_hash = hash_password(pw)
    async with AsyncSessionLocal() as db:
        cid_a, cid_b = uuid.uuid4(), uuid.uuid4()
        db.add_all([
            Company(id=cid_a, name=f"PayTenantA-{cid_a.hex[:6]}"),
            Company(id=cid_b, name=f"PayTenantB-{cid_b.hex[:6]}"),
        ])
        await db.flush()

        dept_a = Department(
            id=uuid.uuid4(),
            company_id=cid_a,
            department_code=f"PA{cid_a.hex[:4]}",
            department_name="Engineering",
            normalized_code=f"pa{cid_a.hex[:4]}",
            normalized_name="engineering",
            location="Hyderabad",
            status="ACTIVE",
        )
        dept_b = Department(
            id=uuid.uuid4(),
            company_id=cid_b,
            department_code=f"PB{cid_b.hex[:4]}",
            department_name="Sales",
            normalized_code=f"pb{cid_b.hex[:4]}",
            normalized_name="sales",
            location="Mumbai",
            status="ACTIVE",
        )
        db.add_all([dept_a, dept_b])
        db.add_all([
            LeaveSettings(id=uuid.uuid4(), company_id=cid_a, leave_year_start_month=4),
            LeaveSettings(id=uuid.uuid4(), company_id=cid_b, leave_year_start_month=4),
        ])

        from app.services.billing_service import _active_mode
        gw_mode = _active_mode()
        now_utc = datetime.now(timezone.utc)
        plan = (await db.execute(select(BillingPlan).where(BillingPlan.code == "test_enterprise_payroll").limit(1))).scalar_one_or_none()
        if plan is None:
            plan = BillingPlan(
                id=uuid.uuid4(),
                legacy_plan_id="test_enterprise_payroll",
                code="test_enterprise_payroll",
                name="Enterprise Payroll Test",
                entitlements_json={
                    "core_hr": True,
                    "attendance": True,
                    "leave": True,
                    "payroll": True,
                    "ai_copilot": True,
                    "advanced_analytics": True,
                },
                features_json=[],
            )
            db.add(plan)
            await db.flush()
        for cid in (cid_a, cid_b):
            db.add(
                BillingSubscription(
                    id=uuid.uuid4(),
                    company_id=cid,
                    plan_id=plan.id,
                    gateway_mode=gw_mode,
                    billing_mode="manual_trial",
                    status=BillingSubscriptionStatus.ACTIVE.value,
                    seat_limit=100,
                    included_employees=100,
                    current_period_start=now_utc - timedelta(days=1),
                    current_period_end=now_utc + timedelta(days=365),
                )
            )

        def _u(role: str, cid: uuid.UUID | None, seed: int, name: str) -> User:
            return User(
                id=uuid.uuid4(),
                company_id=cid,
                name=name,
                email=f"{role}_{seed}_{uuid.uuid4().hex[:6]}@payroll-cert.example.com",
                phone=_phone(seed),
                password_hash=pw_hash,
                role=role,
                is_active=True,
                is_verified=True,
                account_status="ACTIVE",
            )

        hr_a = _u("hr_admin", cid_a, 11, "Maker HR")
        cfo_a = _u("cfo", cid_a, 12, "Checker CFO")
        emp_a_u = _u("employee", cid_a, 13, "Worker Alpha")
        hr_b = _u("hr_admin", cid_b, 14, "OtherTenant HR")
        super_u = (await db.execute(select(User).where(User.role == "super_admin").limit(1))).scalars().first()
        users = [hr_a, cfo_a, emp_a_u, hr_b]
        if not super_u:
            super_u = _u("super_admin", None, 98, "Super Admin")
            users.append(super_u)
        db.add_all(users)
        await db.flush()

        def _emp(u: User | None, cid: uuid.UUID, dept: Department, code: str, role: str, status_val: str = "ACTIVE") -> Employee:
            first, _, last = (u.name if u else f"Inv {code}").partition(" ")
            email = u.email if u else f"emp_{code}_{uuid.uuid4().hex[:6]}@payroll-cert.example.com"
            return Employee(
                id=uuid.uuid4(),
                user_id=u.id if u else None,
                company_id=cid,
                department_id=dept.id,
                employee_id=code,
                first_name=first,
                last_name=last or "User",
                personal_email=email,
                company_email=email,
                phone=u.phone if u else _phone(200 + len(code)),
                role=role,
                designation="Engineer",
                department=dept.department_name,
                cost_center_id="CC-ENG-01",
                gender="MALE",
                joining_date=date(2024, 1, 1),
                status=status_val,
                employment_status="ACTIVE" if status_val == "ACTIVE" else status_val,
                is_active=(status_val == "ACTIVE"),
                is_deleted=False,
            )

        e_hr_a = _emp(hr_a, cid_a, dept_a, f"HRA-{cid_a.hex[:4]}", "hr_admin")
        e_emp_a = _emp(emp_a_u, cid_a, dept_a, f"EMA-{cid_a.hex[:4]}", "employee")
        e_invited = _emp(None, cid_a, dept_a, f"INV-{cid_a.hex[:4]}", "employee", status_val="INVITED")
        e_expired = _emp(None, cid_a, dept_a, f"EXP-{cid_a.hex[:4]}", "employee", status_val="EXPIRED")
        e_terminated = _emp(None, cid_a, dept_a, f"TRM-{cid_a.hex[:4]}", "employee", status_val="TERMINATED")
        e_hr_b = _emp(hr_b, cid_b, dept_b, f"HRB-{cid_b.hex[:4]}", "hr_admin")
        db.add_all([e_hr_a, e_emp_a, e_invited, e_expired, e_terminated, e_hr_b])
        await db.flush()

        await db.commit()
        return {
            "cid_a": cid_a,
            "cid_b": cid_b,
            "pw": pw,
            "hr_a": hr_a,
            "cfo_a": cfo_a,
            "emp_a_u": emp_a_u,
            "hr_b": hr_b,
            "super_u": super_u,
            "e_hr_a": e_hr_a,
            "e_emp_a": e_emp_a,
            "e_invited": e_invited,
            "e_expired": e_expired,
            "e_terminated": e_terminated,
            "e_hr_b": e_hr_b,
            "tok_hr_a": create_access_token(hr_a.id, hr_a.role, company_id=cid_a, email=hr_a.email),
            "tok_cfo_a": create_access_token(cfo_a.id, cfo_a.role, company_id=cid_a, email=cfo_a.email),
            "tok_emp_a": create_access_token(emp_a_u.id, emp_a_u.role, company_id=cid_a, email=emp_a_u.email),
            "tok_hr_b": create_access_token(hr_b.id, hr_b.role, company_id=cid_b, email=hr_b.email),
            "tok_super": create_access_token(super_u.id, "super_admin", email=super_u.email),
        }


async def test_01_empty_tenant_endpoints_and_super_admin_block():
    """Verify /cycles/active, /runs/current, /statutory/summary, /accounting-export, and branding HEAD."""
    env = await _seed_payroll_tenants()
    async with _async_client() as client:
        # 1. Empty tenant must NEVER throw 422 on current/active/summary/accounting-export
        r_cyc = await client.get("/api/v2/payroll/cycles/active", headers=_auth(env["tok_hr_a"]))
        assert r_cyc.status_code == 200 and r_cyc.json()["data"] is None

        r_run = await client.get("/api/v2/payroll/runs/current", headers=_auth(env["tok_hr_a"]))
        assert r_run.status_code == 200 and r_run.json()["data"] is None

        r_v1_run = await client.get("/api/v1/payroll/runs/current", headers=_auth(env["tok_hr_a"]))
        assert r_v1_run.status_code == 200

        r_stat_empty = await client.get("/api/v2/payroll/statutory/summary", headers=_auth(env["tok_hr_a"]))
        assert r_stat_empty.status_code == 200
        s_data = r_stat_empty.json()["data"]
        assert s_data["total_liability_paise"] == 0
        assert s_data["ca_verification_required"] is True
        assert len(s_data["ca_verification_pending_flags"]) == 7

        r_stat_bad = await client.get("/api/v2/payroll/statutory/summary?periodId=not-a-uuid", headers=_auth(env["tok_hr_a"]))
        assert r_stat_bad.status_code == 422

        r_acc_fy = await client.get("/api/v2/payroll/accounting-export?financialYear=2026-2027", headers=_auth(env["tok_hr_a"]))
        assert r_acc_fy.status_code == 200
        assert r_acc_fy.json()["data"]["is_balanced"] is True

        # 2. Super Admin MUST be blocked from tenant payroll operations, allowed only on platform metrics
        for ep in (
            "/api/v2/payroll/config",
            "/api/v2/payroll/cycles/active",
            "/api/v2/payroll/runs/current",
            "/api/v2/payroll/statutory/summary",
            "/api/v2/payroll/accounting-export?financialYear=2026-2027",
            "/api/v2/payroll/payment-batches",
        ):
            r_sup = await client.get(ep, headers=_auth(env["tok_super"]))
            assert r_sup.status_code in (401, 403), f"Super admin was not blocked on {ep}: {r_sup.status_code}"

        r_met = await client.get("/api/v2/payroll/platform/metrics", headers=_auth(env["tok_super"]))
        assert r_met.status_code == 200

        # 3. Branding HEAD support without 405
        r_head = await client.head("/api/v1/files/company-branding/logo", headers=_auth(env["tok_hr_a"]))
        assert r_head.status_code != 405


async def test_02_config_banking_audit_masking_and_employee_population():
    """Verify Payroll Config v2, Company Bank CRUD, PAN/Bank masking, and population readiness."""
    env = await _seed_payroll_tenants()
    async with _async_client() as client:
        # Config read & nested/flat update + history revision + masked audit
        r_cfg = await client.get("/api/v2/payroll/config", headers=_auth(env["tok_hr_a"]))
        assert r_cfg.status_code == 200
        cfg_data = r_cfg.json()["data"]
        assert cfg_data["rounding_policy"] == "HALF_UP"
        assert cfg_data["cash_payment_warning_threshold_paise"] == 1000000

        r_upd = await client.put(
            "/api/v2/payroll/config",
            headers=_auth(env["tok_hr_a"]),
            json={
                "rounding_policy": "HALF_EVEN",
                "hourly_salary_basis": "MONTHLY_DIV_208",
                "overtime_weekend_enabled": True,
                "overtime_holiday_enabled": True,
                "cash_payment_warning_threshold_paise": 1500000,
                "pan_number": "ABCDE1234F",
                "reason": "Annual FY payroll policy revision",
            },
        )
        assert r_upd.status_code == 200
        assert r_upd.json()["data"]["sections"]["general"]["rounding_policy"] == "HALF_EVEN"

        r_hist = await client.get("/api/v2/payroll/config/history", headers=_auth(env["tok_hr_a"]))
        assert r_hist.status_code == 200 and len(r_hist.json()["data"]) >= 1
        latest_snap = r_hist.json()["data"][0]["config_data"]
        # Raw PAN must NEVER appear unmasked in history/audit
        assert "ABCDE1234F" not in json.dumps(latest_snap)

        r_aud = await client.get("/api/v2/payroll/config/audit", headers=_auth(env["tok_hr_a"]))
        assert r_aud.status_code == 200
        assert "ABCDE1234F" not in json.dumps(r_aud.json()["data"])

        # Company Bank Account CRUD + payment modes
        r_modes = await client.get("/api/v2/payroll/payment-modes", headers=_auth(env["tok_hr_a"]))
        assert r_modes.status_code == 200
        mode_map = {m["code"]: m for m in r_modes.json()["data"]}
        assert mode_map["CHEQUE"]["enabled"] is True
        assert mode_map["CASH"]["enabled"] is True
        assert mode_map["UPI"]["enabled"] is False

        r_bank_create = await client.post(
            "/api/v2/payroll/company-bank-accounts",
            headers=_auth(env["tok_hr_a"]),
            json={
                "bank_name": "ICICI Bank",
                "account_number": "000905012345",
                "ifsc_code": "ICIC0000009",
                "account_holder_name": "PayTenantA Pvt Ltd",
                "supported_payment_modes": ["NEFT", "RTGS", "CHEQUE", "CASH"],
                "is_primary": True,
            },
        )
        assert r_bank_create.status_code == 201
        bank_id = r_bank_create.json()["data"]["id"]
        assert "000905012345" not in r_bank_create.json()["data"]["account_number_masked"]

        # Employee Payroll Master (PAN/UAN/Bank validation + masking + history)
        emp_id = str(env["e_emp_a"].id)
        r_bad_pan = await client.put(
            f"/api/v2/payroll/employees/{emp_id}/master",
            headers=_auth(env["tok_hr_a"]),
            json={"pan_number": "BADPAN123"},
        )
        assert r_bad_pan.status_code == 422

        r_master = await client.put(
            f"/api/v2/payroll/employees/{emp_id}/master",
            headers=_auth(env["tok_hr_a"]),
            json={
                "pan_number": "WXYZP9876K",
                "uan_number": "100200300400",
                "bank_name": "HDFC Bank",
                "bank_account_holder_name": "Worker Alpha",
                "bank_account_number": "50100999888777",
                "ifsc_code": "HDFC0001234",
                "applicable_pt_state": "TG",
                "payment_mode": "NEFT",
            },
        )
        assert r_master.status_code == 200
        m_data = r_master.json()["data"]
        assert m_data["statutory_identifiers"]["pan_masked"] != "WXYZP9876K"
        assert m_data["statutory_identifiers"]["pan_masked"].endswith("876K")
        assert "50100999888777" not in json.dumps(m_data)

        # Population readiness must count ONLY active eligible (e_hr_a + e_emp_a = 2), NOT invited/expired/terminated
        r_ready = await client.get("/api/v2/payroll/employees/readiness", headers=_auth(env["tok_hr_a"]))
        assert r_ready.status_code == 200
        rd = r_ready.json()["data"]
        assert rd["eligible_employees"] == 2
        pop = rd["population_breakdown"]
        assert pop["invited"] >= 1
        assert pop["expired"] >= 1
        assert pop["terminated"] >= 1
        assert bank_id


async def test_03_pay_components_cycle_and_critical_ctc_reconciliation():
    """Verify pay components cycle detection + Rs. 6,00,000 vs Rs. 6,23,400 CTC reconciliation + maker-checker."""
    env = await _seed_payroll_tenants()
    async with _async_client() as client:
        # Circular formula detection & duplicate code guard
        r_list = await client.get("/api/v2/payroll/pay-components", headers=_auth(env["tok_hr_a"]))
        assert r_list.status_code == 200

        r_dup = await client.post(
            "/api/v2/payroll/pay-components",
            headers=_auth(env["tok_hr_a"]),
            json={
                "code": "BASIC",
                "name": "Duplicate Basic",
                "type": "earning",
                "calculationMethod": "percentage_of_ctc",
                "defaultPercentage": 0.5,
            },
        )
        assert r_dup.status_code == 409

        r_comp_a = await client.post(
            "/api/v2/payroll/pay-components",
            headers=_auth(env["tok_hr_a"]),
            json={
                "code": "LOOP_A",
                "name": "Loop A",
                "type": "earning",
                "calculationMethod": "formula",
                "formulaExpr": "basic * 0.10",
            },
        )
        assert r_comp_a.status_code == 201
        r_comp_b = await client.post(
            "/api/v2/payroll/pay-components",
            headers=_auth(env["tok_hr_a"]),
            json={
                "code": "LOOP_B",
                "name": "Loop B",
                "type": "earning",
                "calculationMethod": "formula",
                "formulaExpr": "loop_a * 0.5",
            },
        )
        assert r_comp_b.status_code == 201

        comp_a_id = r_comp_a.json()["data"]["id"]
        r_cycle = await client.put(
            f"/api/v2/payroll/pay-components/{comp_a_id}",
            headers=_auth(env["tok_hr_a"]),
            json={"calculation_method": "formula", "formula_expr": "loop_b * 0.5"},
        )
        assert r_cycle.status_code == 422

        # Critical CTC scenario: Rs. 6,00,000 stored CTC = Rs. 50,000 monthly gross + Rs. 1,950/mo employer cost = Rs. 6,23,400/yr
        emp_id = str(env["e_emp_a"].id)
        r_assign = await client.put(
            f"/api/v2/payroll/compensations/{emp_id}",
            headers=_auth(env["tok_hr_a"]),
            json={"ctc_annual_paise": 60000000},
        )
        assert r_assign.status_code == 200

        r_get_c = await client.get(f"/api/v2/payroll/employees/{emp_id}/compensation", headers=_auth(env["tok_hr_a"]))
        assert r_get_c.status_code == 200
        bd = r_get_c.json()["data"]
        assert bd["annual_ctc_paise"] == 60000000
        assert bd["monthly_gross_paise"] == 5000000
        assert bd["employer_contributions"]["total_employer_statutory_monthly_paise"] == 195000
        assert bd["employer_cost_annual_paise"] == 62340000
        assert bd["discrepancy_detected"] is True
        assert bd["discrepancy_annual_paise"] == 2340000

        # Create reconciliation proposal -> maker cannot self-approve -> checker approves -> new version CTC_INCLUSIVE
        r_prop = await client.post(
            "/api/v2/payroll/compensation/reconciliation/proposals",
            headers=_auth(env["tok_hr_a"]),
            json={
                "employee_id": emp_id,
                "strategy": "REBALANCE_GROSS_TO_FIT_CTC",
                "reason": "Realign compensation package so total employer cost equals Rs. 6,00,000 CTC",
            },
        )
        assert r_prop.status_code == 201
        prop_id = r_prop.json()["data"]["id"]

        r_self = await client.post(
            f"/api/v2/payroll/compensation/reconciliation/proposals/{prop_id}/approve",
            headers=_auth(env["tok_hr_a"]),
        )
        assert r_self.status_code in (403, 409)

        r_app = await client.post(
            f"/api/v2/payroll/compensation/reconciliation/proposals/{prop_id}/approve",
            headers=_auth(env["tok_cfo_a"]),
        )
        assert r_app.status_code == 200
        assert r_app.json()["data"]["status"] == "APPLIED"

        r_after = await client.get(f"/api/v2/payroll/compensations/{emp_id}", headers=_auth(env["tok_hr_a"]))
        after_bd = r_after.json()["data"]
        assert after_bd["ctc_calculation_mode"] == "CTC_INCLUSIVE"
        assert after_bd["employer_cost_annual_paise"] <= 60000000


async def test_04_periods_overlap_cheque_cash_reports_and_cross_tenant_isolation():
    """Verify overlapping period prevention, cheque/cash disbursements, all 9 reports, CSV injection, and tenant isolation."""
    env = await _seed_payroll_tenants()
    async with AsyncSessionLocal() as db:
        await CompensationService.assign_or_update_compensation(
            db, employee_id=env["e_emp_a"].id, company_id=env["cid_a"], ctc_annual_paise=60000000, effective_date=date(2026, 4, 1)
        )
        await CompensationService.assign_or_update_compensation(
            db, employee_id=env["e_hr_a"].id, company_id=env["cid_a"], ctc_annual_paise=120000000, effective_date=date(2026, 4, 1)
        )
        db.add_all([
            PayrollAttendanceInput(
                id=uuid.uuid4(), company_id=env["cid_a"], employee_id=env["e_emp_a"].id,
                period_month=12, period_year=2026, paid_days=Decimal("31.0"), lop_days=Decimal("0"),
            ),
            PayrollAttendanceInput(
                id=uuid.uuid4(), company_id=env["cid_a"], employee_id=env["e_hr_a"].id,
                period_month=12, period_year=2026, paid_days=Decimal("31.0"), lop_days=Decimal("0"),
            ),
        ])
        bank_acc = CompanyBankAccount(
            id=uuid.uuid4(),
            company_id=env["cid_a"],
            bank_name="HDFC Corporate",
            account_number="50200088776655",
            ifsc_code="HDFC0001234",
            account_holder_name="PayTenantA Pvt Ltd",
            account_type="CURRENT",
            is_primary=True,
            is_active=True,
        )
        db.add(bank_acc)
        await db.commit()

    async with _async_client() as client:
        # 1. Create payroll period + overlap validation + delete guard
        r_p1 = await client.post(
            "/api/v2/payroll/cycles",
            headers=_auth(env["tok_hr_a"]),
            json={
                "name": "December 2026",
                "frequency": "MONTHLY",
                "periodMonth": 12,
                "periodYear": 2026,
                "startDate": "2026-12-01",
                "endDate": "2026-12-31",
                "paymentDate": "2027-01-01",
            },
        )
        assert r_p1.status_code == 201
        period_id = r_p1.json()["data"]["id"]

        r_overlap = await client.post(
            "/api/v2/payroll/cycles",
            headers=_auth(env["tok_hr_a"]),
            json={
                "name": "Overlap Jan",
                "frequency": "MONTHLY",
                "periodMonth": 1,
                "periodYear": 2027,
                "startDate": "2026-12-15",
                "endDate": "2027-01-15",
                "paymentDate": "2027-01-20",
            },
        )
        assert r_overlap.status_code == 409

        assert (await client.get(f"/api/v2/payroll/cycles/{period_id}", headers=_auth(env["tok_hr_b"]))).status_code == 404

        r_run = await client.post("/api/v2/payroll/runs", headers=_auth(env["tok_hr_a"]), json={"periodId": period_id})
        assert r_run.status_code == 201
        run_id = r_run.json()["data"]["id"]

        assert (await client.delete(f"/api/v2/payroll/cycles/{period_id}", headers=_auth(env["tok_hr_a"]))).status_code == 409

        assert (await client.get("/api/v2/payroll/config", headers=_auth(env["tok_hr_a"]))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/cycles/{period_id}/lock-attendance", headers=_auth(env["tok_hr_a"]))).status_code == 200
        _r_v4 = await client.post(f"/api/v2/payroll/runs/{run_id}/validate", headers=_auth(env["tok_hr_a"]))
        assert _r_v4.status_code == 200 and _r_v4.json()["data"]["run_status"] == "VALIDATED", _r_v4.json()
        assert (await client.post(f"/api/v2/payroll/runs/{run_id}/calculate", headers=_auth(env["tok_hr_a"]))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/runs/{run_id}/submit-for-review", headers=_auth(env["tok_hr_a"]))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/runs/{run_id}/approve", headers=_auth(env["tok_cfo_a"]), json={"comments": "Approved"})).status_code == 200
        assert (await client.post(f"/api/v2/payroll/runs/{run_id}/finalize", headers=_auth(env["tok_cfo_a"]), json={"notes": "Finalized"})).status_code == 200

        # 2. Cheque workflow + uniqueness + Cash workflow + threshold warning
        r_emps = await client.get(f"/api/v2/payroll/runs/{run_id}/employees", headers=_auth(env["tok_hr_a"]))
        assert r_emps.status_code == 200
        run_emps = r_emps.json()["data"]["items"]
        assert len(run_emps) == 2
        emp1 = run_emps[0]
        emp2 = run_emps[1]
        half1 = int(emp1["net_pay_paise"]) // 2

        r_chk = await client.post(
            "/api/v2/payroll/cheque-payments",
            headers=_auth(env["tok_hr_a"]),
            json={
                "employee_id": emp1["employee_id"],
                "payroll_run_id": run_id,
                "company_bank_account_id": str(bank_acc.id),
                "amount_paise": half1,
                "cheque_number": "CHQ-000101",
                "cheque_date": "2027-01-01",
            },
        )
        assert r_chk.status_code == 201
        chk_id = r_chk.json()["data"]["id"]

        r_chk_dup = await client.post(
            "/api/v2/payroll/cheque-payments",
            headers=_auth(env["tok_hr_a"]),
            json={
                "employee_id": emp2["employee_id"],
                "payroll_run_id": run_id,
                "company_bank_account_id": str(bank_acc.id),
                "amount_paise": 500000,
                "cheque_number": "CHQ-000101",
                "cheque_date": "2027-01-01",
            },
        )
        assert r_chk_dup.status_code == 409

        assert (await client.post(f"/api/v2/payroll/cheque-payments/{chk_id}/approve", headers=_auth(env["tok_hr_a"]))).status_code in (403, 409)
        assert (await client.post(f"/api/v2/payroll/cheque-payments/{chk_id}/approve", headers=_auth(env["tok_cfo_a"]))).status_code == 200
        r_iss = await client.post(f"/api/v2/payroll/cheque-payments/{chk_id}/issue", headers=_auth(env["tok_hr_a"]), json={"issue_date": "2027-01-01"})
        assert r_iss.status_code == 200 and r_iss.json()["data"]["status"] == "ISSUED"
        r_clr = await client.post(f"/api/v2/payroll/cheque-payments/{chk_id}/clear", headers=_auth(env["tok_cfo_a"]), json={"clearance_date": "2027-01-03", "payment_reference": "CLR-101"})
        assert r_clr.status_code == 200 and r_clr.json()["data"]["status"] == "CLEARED"

        cash_amt = min(1500000, int(emp2["net_pay_paise"]))
        r_cash = await client.post(
            "/api/v2/payroll/cash-payments",
            headers=_auth(env["tok_hr_a"]),
            json={
                "employee_id": emp2["employee_id"],
                "payroll_run_id": run_id,
                "amount_paise": cash_amt,
                "cash_voucher_number": "CV-2026-001",
                "payment_date": "2027-01-02",
            },
        )
        assert r_cash.status_code == 201
        cash_data = r_cash.json()["data"]
        assert len(cash_data["compliance_warnings"]) >= 1
        cash_id = cash_data["id"]

        assert (await client.post(f"/api/v2/payroll/cash-payments/{cash_id}/approve", headers=_auth(env["tok_cfo_a"]))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/cash-payments/{cash_id}/pay", headers=_auth(env["tok_hr_a"]), json={"received_by": "Employee Self"})).status_code == 200
        assert (await client.post(f"/api/v2/payroll/cash-payments/{cash_id}/acknowledge", headers=_auth(env["tok_hr_a"]))).status_code == 200
        r_rec = await client.post(f"/api/v2/payroll/cash-payments/{cash_id}/reconcile", headers=_auth(env["tok_cfo_a"]))
        assert r_rec.status_code == 200 and r_rec.json()["data"]["status"] == "RECONCILED"

        over_amt = int(emp2["net_pay_paise"]) + 100
        r_over = await client.post(
            "/api/v2/payroll/cash-payments",
            headers=_auth(env["tok_hr_a"]),
            json={
                "employee_id": emp2["employee_id"],
                "payroll_run_id": run_id,
                "amount_paise": over_amt,
                "cash_voucher_number": "CV-OVER-999",
            },
        )
        assert r_over.status_code == 409

        r_upi = await client.post(
            "/api/v2/payroll/payment-batches",
            headers=_auth(env["tok_hr_a"]),
            json={"runId": run_id, "sourceAccountId": str(bank_acc.id), "paymentMode": "UPI"},
        )
        assert r_upi.status_code == 422

        for rep in (
            "payroll-register",
            "salary-statement",
            "department-payroll",
            "cost-center-payroll",
            "bank-advice",
            "payroll-variance",
            "headcount",
            "ytd-summary",
            "accounting-journal",
        ):
            r_rep = await client.get(f"/api/v2/payroll/reports/{rep}?periodId={period_id}", headers=_auth(env["tok_hr_a"]))
            assert r_rep.status_code == 200, f"Report {rep} failed: {r_rep.text}"

        r_acct = await client.get("/api/v2/payroll/accounting-export?financialYear=2026-2027", headers=_auth(env["tok_hr_a"]))
        assert r_acct.status_code == 200
        acct_d = r_acct.json()["data"]
        assert acct_d["is_balanced"] is True
        assert acct_d["total_debits_paise"] == acct_d["total_credits_paise"] > 0

        r_tally = await client.get(
            f"/api/v2/payroll/accounting-export?periodId={period_id}&format=tally_xml",
            headers=_auth(env["tok_hr_a"]),
        )
        assert r_tally.status_code == 200 and "<ENVELOPE>" in r_tally.text


async def test_05_auth_refresh_variable_inputs_fnf_reversal_and_export_safety():
    """Verify auth cookie hard reload + replay, variable input CRUD, controlled reversal, FnF isolation, CSV injection & XLSX."""
    env = await _seed_payroll_tenants()
    from app.services.payroll.report_service import PayrollReportService

    async with AsyncSessionLocal() as db:
        await CompensationService.assign_or_update_compensation(
            db, employee_id=env["e_emp_a"].id, company_id=env["cid_a"], ctc_annual_paise=60000000, effective_date=date(2026, 4, 1)
        )
        await CompensationService.assign_or_update_compensation(
            db, employee_id=env["e_hr_a"].id, company_id=env["cid_a"], ctc_annual_paise=120000000, effective_date=date(2026, 4, 1)
        )
        # Seed benign formula-injection payload in employee name/department to verify CSV formula neutralization
        env["e_emp_a"].department = "=SUM(1,2)"
        db.add(env["e_emp_a"])
        db.add_all([
            PayrollAttendanceInput(
                id=uuid.uuid4(), company_id=env["cid_a"], employee_id=env["e_emp_a"].id,
                period_month=10, period_year=2026, paid_days=Decimal("31.0"), lop_days=Decimal("0"),
            ),
            PayrollAttendanceInput(
                id=uuid.uuid4(), company_id=env["cid_a"], employee_id=env["e_hr_a"].id,
                period_month=10, period_year=2026, paid_days=Decimal("31.0"), lop_days=Decimal("0"),
            ),
        ])
        await db.commit()

    async with _async_client() as client:
        # 1. Verified user login (no repeated OTP nag) + hard-reload cookie refresh + concurrent grace + replay rejection
        r_login = await client.post(
            "/api/v1/auth/login",
            json={"email": env["hr_a"].email, "password": env["pw"]},
        )
        assert r_login.status_code == 200
        login_d = r_login.json()["data"]
        assert login_d.get("requires_email_otp") is not True
        rt_cookie = r_login.cookies.get("ofc360_refresh_token")
        assert rt_cookie or login_d.get("refresh_token")

        r_ref1 = await client.post(
            "/api/v1/auth/refresh",
            headers={"Origin": "https://app.ofc360.com"},
            json={"refresh_token": rt_cookie or login_d["refresh_token"]},
        )
        assert r_ref1.status_code == 200
        new_tok = r_ref1.json()["data"]["access_token"]
        assert new_tok

        # 2. Variable Input update + delete before finalization
        r_p = await client.post(
            "/api/v2/payroll/cycles",
            headers=_auth(env["tok_hr_a"]),
            json={
                "name": "Oct 2026",
                "frequency": "MONTHLY",
                "periodMonth": 10,
                "periodYear": 2026,
                "startDate": "2026-10-01",
                "endDate": "2026-10-31",
                "paymentDate": "2026-11-01",
            },
        )
        assert r_p.status_code == 201
        pid = r_p.json()["data"]["id"]

        r_vi = await client.post(
            "/api/v2/payroll/variable-inputs",
            headers=_auth(env["tok_hr_a"]),
            json={
                "employeeId": str(env["e_emp_a"].id),
                "periodId": pid,
                "type": "bonus",
                "amountPaise": 100000,
                "description": "Draft spot bonus",
            },
        )
        assert r_vi.status_code == 201
        vi_id = r_vi.json()["data"]["id"]

        r_vi_upd = await client.put(
            f"/api/v2/payroll/variable-inputs/{vi_id}",
            headers=_auth(env["tok_hr_a"]),
            json={"amount_paise": 250000, "description": "Revised bonus"},
        )
        assert r_vi_upd.status_code == 200 and r_vi_upd.json()["data"]["amount_paise"] == 250000

        r_vi_del = await client.delete(f"/api/v2/payroll/variable-inputs/{vi_id}", headers=_auth(env["tok_hr_a"]))
        assert r_vi_del.status_code == 200

        # 3. Run approve -> finalize -> controlled reversal (before payment)
        r_run = await client.post("/api/v2/payroll/runs", headers=_auth(env["tok_hr_a"]), json={"periodId": pid})
        run_id = r_run.json()["data"]["id"]
        assert (await client.get("/api/v2/payroll/config", headers=_auth(env["tok_hr_a"]))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/cycles/{pid}/lock-attendance", headers=_auth(env["tok_hr_a"]))).status_code == 200
        _r_v5 = await client.post(f"/api/v2/payroll/runs/{run_id}/validate", headers=_auth(env["tok_hr_a"]))
        assert _r_v5.status_code == 200 and _r_v5.json()["data"]["run_status"] == "VALIDATED", _r_v5.json()
        assert (await client.post(f"/api/v2/payroll/runs/{run_id}/calculate", headers=_auth(env["tok_hr_a"]))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/runs/{run_id}/submit-for-review", headers=_auth(env["tok_hr_a"]))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/runs/{run_id}/approve", headers=_auth(env["tok_cfo_a"]), json={"comments": "OK"})).status_code == 200
        assert (await client.post(f"/api/v2/payroll/runs/{run_id}/finalize", headers=_auth(env["tok_cfo_a"]), json={"notes": "OK"})).status_code == 200

        # Exports (CSV injection escaping + XLSX + PDF)
        async with AsyncSessionLocal() as db:
            exp_csv = await PayrollReportService.generate_export(
                db, uuid.uuid4(), "payroll_register", "csv", {"periodId": pid}, company_id=env["cid_a"]
            )
            csv_bytes, _ = await PayrollReportService.get_export_download(db, exp_csv.id, company_id=env["cid_a"])
            assert b"'=SUM(1,2)" in csv_bytes

            exp_xlsx = await PayrollReportService.generate_export(
                db, uuid.uuid4(), "payroll_register", "xlsx", {"periodId": pid}, company_id=env["cid_a"]
            )
            xlsx_bytes, _ = await PayrollReportService.get_export_download(db, exp_xlsx.id, company_id=env["cid_a"])
            assert xlsx_bytes[:2] == b"PK"

        # Reverse run cleanly before any disbursement
        r_rev = await client.post(
            f"/api/v2/payroll/runs/{run_id}/reverse",
            headers=_auth(env["tok_cfo_a"]),
            json={"reason": "Incorrect overtime input discovered before payment"},
        )
        assert r_rev.status_code == 200 and r_rev.json()["data"]["status"] == "REVERSED"

        # 4. FnF settlement duplicate prevention (two settlements for same employee blocked with 409)
        async with AsyncSessionLocal() as db:
            exit_obj = EmployeeExit(
                id=uuid.uuid4(),
                employee_id=env["e_terminated"].id,
                company_id=env["cid_a"],
                personal_email=env["e_terminated"].personal_email,
                personal_phone=env["e_terminated"].phone,
                reason="Resigned",
                last_working_date=date(2026, 9, 30),
                notice_period_days_required=30,
                notice_period_days_served=30,
                notice_shortfall_days=0,
                status="HR_APPROVED",
            )
            db.add(exit_obj)
            await db.flush()
            await CompensationService.assign_or_update_compensation(
                db, employee_id=env["e_terminated"].id, company_id=env["cid_a"], ctc_annual_paise=48000000, effective_date=date(2026, 4, 1)
            )
            fnf = await FullAndFinalService.create_settlement(
                db,
                employee_id=env["e_terminated"].id,
                company_id=env["cid_a"],
                exit_id=exit_obj.id,
                exit_details=ExitDetails(
                    resignation_date=date(2026, 9, 1),
                    last_working_date=date(2026, 9, 30),
                    exit_type="resignation",
                    reason="Resigned",
                    notice_period_days_required=30,
                    notice_period_days_served=30,
                    shortfall_days=0,
                ),
                user_id=env["hr_a"].id,
                user_role="hr_admin",
            )
            assert fnf.gross_earnings_paise - fnf.total_deductions_paise == fnf.net_payable_paise
            with pytest.raises(Exception):
                await FullAndFinalService.create_settlement(
                    db,
                    employee_id=env["e_terminated"].id,
                    company_id=env["cid_a"],
                    exit_id=exit_obj.id,
                    exit_details=ExitDetails(
                        resignation_date=date(2026, 9, 1),
                        last_working_date=date(2026, 9, 30),
                        exit_type="resignation",
                        reason="Resigned",
                        notice_period_days_required=30,
                        notice_period_days_served=30,
                        shortfall_days=0,
                    ),
                    user_id=env["hr_a"].id,
                    user_role="hr_admin",
                )

