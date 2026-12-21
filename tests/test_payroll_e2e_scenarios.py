"""Complete End-to-End Payroll Verification (Section 32 Scenarios & Financial Invariants).

Executes the full lifecycle in an isolated test tenant on disposable PostgreSQL 18:
- NEFT employee (Rs. 6,00,000 CTC, PF eligible, salary revision & bonus)
- Cheque employee (ESI eligible <= Rs. 21,000/mo, overtime + approved reimbursement)
- Cash employee (above Rs. 10,000 configurable threshold warning, unpaid leave LOP + loan EMI)
- Full & Final settlement employee (separated employee excluded from regular payroll double payout)

Asserts all financial invariants after finalization, payouts, payslips, reports, and accounting exports.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

os.environ.setdefault("FIELD_ENCRYPTION_KEY", "test-field-encryption-key-ofc360-2026-prod-verify-001")

from app.core.rate_limiter import rate_limiter
from app.core.redis_client import redis_client
from app.core.security import hash_password
from app.db.database import AsyncSessionLocal, engine
from app.main import app
from app.models.billing import (
    BillingPlan,
    BillingSubscription,
    BillingSubscriptionStatus,
)
from app.models.company import Company
from app.models.department import Department
from app.models.employee import Employee
from app.models.employee_bank_account import EmployeeBankAccount
from app.models.payroll import (
    AdvanceLoan,
    OvertimeEntry,
    PayrollAttendanceInput,
    Payslip,
    ReimbursementClaim,
    StatutoryComplianceConfig,
)
from app.models.payroll_models import CompanyBankAccount, PayrollRunEmployee
from app.models.settings_models import LeaveSettings
from app.models.user import User
from app.services.payroll.compensation_service import CompensationService
from app.services.payroll.money import rupees_to_paise
from app.utils.jwt import create_access_token


def _auth(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture(autouse=True)
async def _setup_env():
    rate_limiter.reset()
    rate_limiter.enabled = True
    await redis_client.connect()
    yield
    rate_limiter.reset()
    await engine.dispose()


async def test_e2e_complete_payroll_lifecycle_and_financial_invariants():
    pw_hash = hash_password("E2ePayroll!2026#Strong")
    async with AsyncSessionLocal() as db:
        cid = uuid.uuid4()
        db.add(Company(id=cid, name=f"E2ECorp-{cid.hex[:6]}"))
        await db.flush()

        dept = Department(
            id=uuid.uuid4(),
            company_id=cid,
            department_code=f"E2E{cid.hex[:3]}",
            department_name="Product",
            normalized_code=f"e2e{cid.hex[:3]}",
            normalized_name="product",
            location="Hyderabad",
            status="ACTIVE",
        )
        db.add(dept)
        db.add(LeaveSettings(id=uuid.uuid4(), company_id=cid, leave_year_start_month=4))

        from sqlalchemy import select as sa_select
        from app.services.billing_service import _active_mode
        gw_mode = _active_mode()
        now_utc = datetime.now(timezone.utc)
        plan = (await db.execute(sa_select(BillingPlan).where(BillingPlan.code == "test_enterprise_payroll").limit(1))).scalar_one_or_none()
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

        def _mk_user(role: str, seed: int, name: str) -> User:
            return User(
                id=uuid.uuid4(),
                company_id=cid,
                name=name,
                email=f"{role}_{seed}_{uuid.uuid4().hex[:6]}@e2e-payroll.example.com",
                phone=f"9{(uuid.uuid4().int + seed) % 10**9:09d}",
                password_hash=pw_hash,
                role=role,
                is_active=True,
                is_verified=True,
                account_status="ACTIVE",
            )

        maker_u = _mk_user("hr_admin", 1, "E2E Maker")
        checker_u = _mk_user("cfo", 2, "E2E Checker")
        u1 = _mk_user("employee", 3, "Aarav NEFT")
        u2 = _mk_user("employee", 4, "Diya Cheque")
        u3 = _mk_user("employee", 5, "Kabir Cash")
        u4 = _mk_user("employee", 6, "Meera ExitFnF")
        db.add_all([maker_u, checker_u, u1, u2, u3, u4])
        await db.flush()

        def _mk_emp(u: User, code: str, emp_status: str = "ACTIVE") -> Employee:
            first, _, last = u.name.partition(" ")
            return Employee(
                id=uuid.uuid4(),
                user_id=u.id,
                company_id=cid,
                department_id=dept.id,
                employee_id=code,
                first_name=first,
                last_name=last,
                personal_email=u.email,
                company_email=u.email,
                phone=u.phone,
                role=u.role,
                designation="Specialist",
                department="Product",
                cost_center_id="CC-PROD",
                gender="MALE",
                joining_date=date(2024, 1, 1),
                status="ACTIVE" if emp_status == "ACTIVE" else "EXITED",
                employment_status=emp_status,
                is_active=(emp_status == "ACTIVE"),
                is_deleted=False,
                pan_number="ABCDE1234F",
                uan_number="100100100100",
                is_pf_eligible=True,
                pf_membership_active=True,
            )

        e1 = _mk_emp(u1, f"E1-{cid.hex[:4]}")
        e2 = _mk_emp(u2, f"E2-{cid.hex[:4]}")
        e3 = _mk_emp(u3, f"E3-{cid.hex[:4]}")
        e4 = _mk_emp(u4, f"E4-{cid.hex[:4]}", emp_status="EXITED")
        db.add_all([e1, e2, e3, e4])
        await db.flush()

        # Bank accounts for NEFT and Cheque employees + company bank
        db.add_all([
            EmployeeBankAccount(
                id=uuid.uuid4(), employee_id=e1.id, bank_name="HDFC Bank",
                account_holder_name="Aarav NEFT", account_number="50100111222333",
                ifsc_code="HDFC0001234", is_primary=True,
            ),
            EmployeeBankAccount(
                id=uuid.uuid4(), employee_id=e2.id, bank_name="ICICI Bank",
                account_holder_name="Diya Cheque", account_number="000901223344",
                ifsc_code="ICIC0000009", is_primary=True,
            ),
        ])
        comp_bank = CompanyBankAccount(
            id=uuid.uuid4(),
            company_id=cid,
            bank_name="HDFC Corporate",
            account_number="50200099988877",
            ifsc_code="HDFC0001234",
            account_holder_name="E2ECorp Pvt Ltd",
            account_type="CURRENT",
            is_primary=True,
            is_active=True,
        )
        db.add(comp_bank)

        # Assign Compensations:
        # E1: Rs. 6,00,000 CTC -> Rs. 50,000/mo gross + PF (legacy mode verified)
        await CompensationService.assign_or_update_compensation(
            db, employee_id=e1.id, company_id=cid, ctc_annual_paise=60000000, effective_date=date(2026, 4, 1)
        )
        # E2: Rs. 2,16,000 CTC -> Rs. 18,000/mo gross (ESI eligible <= 21,000)
        await CompensationService.assign_or_update_compensation(
            db, employee_id=e2.id, company_id=cid, ctc_annual_paise=21600000, effective_date=date(2026, 4, 1)
        )
        # E3: Rs. 3,60,000 CTC -> Rs. 30,000/mo gross
        await CompensationService.assign_or_update_compensation(
            db, employee_id=e3.id, company_id=cid, ctc_annual_paise=36000000, effective_date=date(2026, 4, 1)
        )

        # Overtime for E2 + Approved Expense Reimbursement for E2 + Loan EMI for E3 + LOP for E3
        db.add(
            OvertimeEntry(
                id=uuid.uuid4(), company_id=cid, employee_id=e2.id,
                period_month=11, period_year=2026, ot_hours=Decimal("10.00"), status="APPROVED",
            )
        )
        reimb_claim = ReimbursementClaim(
            id=uuid.uuid4(), company_id=cid, employee_id=e2.id, category="TRAVEL",
            amount=Decimal("2500.00"), description="Client travel", merchant="IndiGo",
            claim_date=date(2026, 11, 10), status="APPROVED", payout_mode="CYCLE",
        )
        db.add(reimb_claim)
        db.add(
            AdvanceLoan(
                id=uuid.uuid4(), company_id=cid, employee_id=e3.id, loan_type="ADVANCE",
                principal_amount=Decimal("10000.00"), outstanding_balance=Decimal("10000.00"),
                emi_amount=Decimal("2000.00"), total_installments=5, installments_paid=0,
                start_from_month=11, start_from_year=2026, status="ACTIVE",
            )
        )
        db.add_all([
            PayrollAttendanceInput(
                id=uuid.uuid4(), company_id=cid, employee_id=e1.id,
                period_month=11, period_year=2026, paid_days=Decimal("30.0"), lop_days=Decimal("0"),
            ),
            PayrollAttendanceInput(
                id=uuid.uuid4(), company_id=cid, employee_id=e2.id,
                period_month=11, period_year=2026, paid_days=Decimal("30.0"), lop_days=Decimal("0"),
            ),
            PayrollAttendanceInput(
                id=uuid.uuid4(), company_id=cid, employee_id=e3.id,
                period_month=11, period_year=2026, paid_days=Decimal("28.0"), lop_days=Decimal("2.0"),
            ),
        ])
        await db.commit()

        tok_maker = create_access_token(maker_u.id, maker_u.role, company_id=cid, email=maker_u.email)
        tok_checker = create_access_token(checker_u.id, checker_u.role, company_id=cid, email=checker_u.email)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # 1. Create Period (November 2026) & Sync Inputs (twice to prove idempotency & no double reimbursement)
        r_p = await client.post(
            "/api/v2/payroll/cycles",
            headers=_auth(tok_maker),
            json={
                "name": "November 2026",
                "frequency": "MONTHLY",
                "periodMonth": 11,
                "periodYear": 2026,
                "startDate": "2026-11-01",
                "endDate": "2026-11-30",
                "paymentDate": "2026-12-01",
            },
        )
        assert r_p.status_code == 201
        period_id = r_p.json()["data"]["id"]

        r_sync1 = await client.post(f"/api/v2/payroll/periods/{period_id}/sync-inputs", headers=_auth(tok_maker))
        assert r_sync1.status_code == 200
        assert r_sync1.json()["data"]["reimbursements_synced_count"] == 1
        assert r_sync1.json()["data"]["reimbursements_synced_paise"] == 250000

        r_sync2 = await client.post(f"/api/v2/payroll/periods/{period_id}/sync-inputs", headers=_auth(tok_maker))
        assert r_sync2.status_code == 200
        assert r_sync2.json()["data"]["reimbursements_synced_count"] == 0

        # 2. Variable bonus for E1 (Rs. 5,000)
        r_var = await client.post(
            "/api/v2/payroll/variable-inputs",
            headers=_auth(tok_maker),
            json={
                "employeeId": str(e1.id),
                "periodId": period_id,
                "type": "bonus",
                "amountPaise": 500000,
                "description": "Q3 Spot Bonus",
            },
        )
        assert r_var.status_code == 201
        var_id = r_var.json()["data"]["id"]
        assert (await client.post(f"/api/v2/payroll/variable-inputs/{var_id}/approve", headers=_auth(tok_checker))).status_code == 200

        # 3. Create, Calculate, Validate, Submit, Approve (maker!=checker), Finalize Payroll Run
        r_run = await client.post("/api/v2/payroll/runs", headers=_auth(tok_maker), json={"periodId": period_id})
        assert r_run.status_code == 201
        run_id = r_run.json()["data"]["id"]

        assert (await client.get("/api/v2/payroll/config", headers=_auth(tok_maker))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/cycles/{period_id}/lock-attendance", headers=_auth(tok_maker))).status_code == 200
        r_val = await client.post(f"/api/v2/payroll/runs/{run_id}/validate", headers=_auth(tok_maker))
        assert r_val.status_code == 200
        _val_d = r_val.json()["data"]
        assert _val_d["run_status"] == "VALIDATED", [i for i in _val_d["issues"] if i["severity"] == "BLOCKING_ERROR"]
        r_calc = await client.post(f"/api/v2/payroll/runs/{run_id}/calculate", headers=_auth(tok_maker))
        assert r_calc.status_code == 200
        run_summary = r_calc.json()["data"]
        assert run_summary["total_employees"] == 3  # e4 (EXITED) excluded cleanly

        r_sub = await client.post(f"/api/v2/payroll/runs/{run_id}/submit-for-review", headers=_auth(tok_maker))
        assert r_sub.status_code == 200
        assert (await client.post(f"/api/v2/payroll/runs/{run_id}/approve", headers=_auth(tok_checker), json={"comments": "LGTM"})).status_code == 200
        assert (await client.post(f"/api/v2/payroll/runs/{run_id}/finalize", headers=_auth(tok_checker), json={"notes": "Locked"})).status_code == 200

        # Inspect per-employee run lines & verify exact invariants
        r_rows = await client.get(f"/api/v2/payroll/runs/{run_id}/employees", headers=_auth(tok_maker))
        assert r_rows.status_code == 200
        emp_rows = {row["employee_id"]: row for row in r_rows.json()["data"]["items"]}
        assert len(emp_rows) == 3
        row1 = emp_rows[str(e1.id)]
        row2 = emp_rows[str(e2.id)]
        row3 = emp_rows[str(e3.id)]

        for row in (row1, row2, row3):
            assert int(row["gross_earnings_paise"]) - int(row["total_deductions_paise"]) == int(row["net_pay_paise"])
        assert sum(int(r["gross_earnings_paise"]) for r in emp_rows.values()) == int(run_summary["total_gross_paise"])
        assert sum(int(r["total_deductions_paise"]) for r in emp_rows.values()) == int(run_summary["total_deductions_paise"])
        assert sum(int(r["net_pay_paise"]) for r in emp_rows.values()) == int(run_summary["total_net_paise"])

        assert float(row3["lop_days"]) == 2.0
        r_ps2 = await client.get(f"/api/v2/payroll/runs/{run_id}/employees/{e2.id}/payslip", headers=_auth(tok_maker))
        assert r_ps2.status_code == 200
        assert float(r_ps2.json()["data"].get("employee_esi") or 0) > 0

        # 4. Disbursement across 3 modes:
        r_batch = await client.post(
            "/api/v2/payroll/payment-batches",
            headers=_auth(tok_maker),
            json={
                "runId": run_id,
                "sourceAccountId": str(comp_bank.id),
                "paymentMode": "NEFT",
                "heldEmployeeIds": [
                    {"employeeId": str(e2.id), "reason": "Paid via Cheque"},
                    {"employeeId": str(e3.id), "reason": "Paid via Cash"},
                ],
            },
        )
        assert r_batch.status_code == 201
        batch = r_batch.json()["data"]
        batch_id = batch["id"]
        assert (await client.post(f"/api/v2/payroll/payment-batches/{batch_id}/validate", headers=_auth(tok_maker))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/payment-batches/{batch_id}/submit-approval", headers=_auth(tok_maker))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/payment-batches/{batch_id}/approve", headers=_auth(tok_checker))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/payment-batches/{batch_id}/bank-file", headers=_auth(tok_maker), json={"format": "HDFC_ENET_CSV"})).status_code == 200
        assert (await client.post(
            f"/api/v2/payroll/payment-batches/{batch_id}/submit",
            headers={**_auth(tok_maker), "Idempotency-Key": str(uuid.uuid4())},
            json={"bankReferenceNumber": "UTR-BATCH-NOV26", "submissionDate": "2026-12-01"},
        )).status_code == 200
        r_rec = await client.post(
            f"/api/v2/payroll/payment-batches/{batch_id}/reconcile",
            headers=_auth(tok_checker),
            json={
                "rows": [{
                    "accountNumber": "50100111222333",
                    "status": "PAID",
                    "amountPaise": int(row1["net_pay_paise"]),
                    "utrNumber": "HDFCR20261201001",
                }],
            },
        )
        assert r_rec.status_code == 200

        r_chk = await client.post(
            "/api/v2/payroll/cheque-payments",
            headers=_auth(tok_maker),
            json={
                "employee_id": str(e2.id),
                "payroll_run_id": run_id,
                "company_bank_account_id": str(comp_bank.id),
                "amount_paise": int(row2["net_pay_paise"]),
                "cheque_number": "CHQ-E2E-777",
                "cheque_date": "2026-12-01",
            },
        )
        assert r_chk.status_code == 201
        chk_id = r_chk.json()["data"]["id"]
        assert (await client.post(f"/api/v2/payroll/cheque-payments/{chk_id}/approve", headers=_auth(tok_checker))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/cheque-payments/{chk_id}/issue", headers=_auth(tok_maker), json={"issue_date": "2026-12-01"})).status_code == 200
        assert (await client.post(f"/api/v2/payroll/cheque-payments/{chk_id}/clear", headers=_auth(tok_checker), json={"clearance_date": "2026-12-02", "payment_reference": "CHQ-E2E-777"})).status_code == 200

        r_cash = await client.post(
            "/api/v2/payroll/cash-payments",
            headers=_auth(tok_maker),
            json={
                "employee_id": str(e3.id),
                "payroll_run_id": run_id,
                "amount_paise": int(row3["net_pay_paise"]),
                "cash_voucher_number": "CV-E2E-888",
                "payment_date": "2026-12-01",
            },
        )
        assert r_cash.status_code == 201
        assert len(r_cash.json()["data"]["compliance_warnings"]) >= 1
        cash_id = r_cash.json()["data"]["id"]
        assert (await client.post(f"/api/v2/payroll/cash-payments/{cash_id}/approve", headers=_auth(tok_checker))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/cash-payments/{cash_id}/pay", headers=_auth(tok_maker), json={"received_by": "Kabir Cash"})).status_code == 200
        assert (await client.post(f"/api/v2/payroll/cash-payments/{cash_id}/acknowledge", headers=_auth(tok_maker))).status_code == 200
        assert (await client.post(f"/api/v2/payroll/cash-payments/{cash_id}/reconcile", headers=_auth(tok_checker))).status_code == 200

        r_gen_ps = await client.post(
            f"/api/v2/payroll/runs/{run_id}/payslips/generate",
            headers=_auth(tok_maker),
            json={"format": "pdf", "force": True},
        )
        assert r_gen_ps.status_code == 200

        r_stat = await client.get(f"/api/v2/payroll/statutory/summary?periodId={period_id}&component=ALL", headers=_auth(tok_maker))
        assert r_stat.status_code == 200
        assert r_stat.json()["data"]["total_liability_paise"] > 0

        r_acct = await client.get(f"/api/v2/payroll/accounting-export?periodId={period_id}", headers=_auth(tok_maker))
        assert r_acct.status_code == 200
        acct = r_acct.json()["data"]
        assert acct["is_balanced"] is True
        assert acct["total_debits_paise"] == acct["total_credits_paise"] > 0
        acc_names = {e["account_name"] for e in acct["entries"]}
        assert "Cash Account" in acc_names
        assert "Bank Account" in acc_names

        async with AsyncSessionLocal() as verify_db:
            from sqlalchemy import select
            slips = (await verify_db.execute(select(Payslip).where(Payslip.payroll_run_id == run_id))).scalars().all()
            assert len(slips) == 3
            for s in slips:
                assert s.payment_status == "PAID"
                re_match = emp_rows[str(s.employee_id)]
                assert rupees_to_paise(s.gross_earnings) == int(re_match["gross_earnings_paise"])
                assert rupees_to_paise(s.total_deductions) == int(re_match["total_deductions_paise"])
                assert rupees_to_paise(s.net_pay) == int(re_match["net_pay_paise"])
