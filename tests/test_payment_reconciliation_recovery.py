"""PostgreSQL tests for Task 20 & Task 21 — Payment Batch Reconciliation, UTR Idempotency, Cross-Tenant Isolation & Re-Payout Recovery."""

from datetime import date
import os
import uuid
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.company import Company
from app.models.employee import Employee
from app.models.employee_bank_account import EmployeeBankAccount
from app.models.payroll import PayrollRun, Payslip, StatutoryComplianceConfig
from app.models.payroll_models import (
    CompanyBankAccount,
    Compensation,
    PaymentBatch,
    PaymentBatchItem,
    PayrollPaymentTransaction,
    PayrollPeriod,
    PayrollRunEmployee,
)
from app.models.user import User, UserAccountStatus, UserRole
from app.services.payroll.payment_batch_service import PaymentBatchService
from payroll_disposable_guard import require_disposable_postgres

pytestmark = pytest.mark.asyncio
TEST_DATABASE_URL = os.getenv("PAYROLL_POSTGRES_TEST_URL")


@pytest.fixture
async def pay_pg():
    if not TEST_DATABASE_URL:
        pytest.skip("PAYROLL_POSTGRES_TEST_URL is required")
    url = require_disposable_postgres(TEST_DATABASE_URL, os.getenv("PAYROLL_TEST_DISPOSABLE"))
    engine = create_async_engine(url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        assert await session.scalar(text("SELECT current_database()")) == url.database
        yield session
    await engine.dispose()


async def _seed_locked_run_for_payment(db):
    company_id = uuid.uuid4()
    other_company_id = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    c = Company(id=company_id, name=f"PayRecon {company_id.hex[:6]}")
    other_c = Company(id=other_company_id, name=f"Foreign {other_company_id.hex[:6]}")
    maker = User(
        id=maker_id, company_id=company_id, name="Maker", email=f"pm_{maker_id.hex[:6]}@ex.com",
        phone=f"91{maker_id.int % 10**8:08d}", password_hash="x", role=UserRole.PAYROLL_ADMIN,
        account_status=UserAccountStatus.ACTIVE.value, is_active=True, is_verified=True,
    )
    checker = User(
        id=checker_id, company_id=company_id, name="Checker", email=f"pc_{checker_id.hex[:6]}@ex.com",
        phone=f"92{checker_id.int % 10**8:08d}", password_hash="x", role=UserRole.FINANCE_ADMIN,
        account_status=UserAccountStatus.ACTIVE.value, is_active=True, is_verified=True,
    )
    cfg = StatutoryComplianceConfig(
        company_id=company_id, is_active=True, effective_from=date(2024, 1, 1),
        payroll_maker_checker_enforced=True, pt_state="UP",
    )
    bank_src = CompanyBankAccount(
        id=uuid.uuid4(), company_id=company_id, bank_name="HDFC",
        account_number="50200011223344", ifsc_code="HDFC0000512",
        account_holder_name="PayRecon Pvt Ltd", account_type="CURRENT", is_primary=True, is_active=True,
    )
    period = PayrollPeriod(
        id=uuid.uuid4(), company_id=company_id, name="Dec 2026",
        start_date=date(2026, 12, 1), end_date=date(2026, 12, 31),
        pay_date=date(2026, 12, 31), period_month=12, period_year=2026, status="LOCKED",
    )
    run = PayrollRun(
        id=uuid.uuid4(), company_id=company_id, period_id=period.id,
        run_number=f"PR-{uuid.uuid4().hex[:8]}", period_month=12, period_year=2026,
        status="LOCKED", is_locked=True, created_by=maker_id, processed_by=maker_id,
    )
    e1 = Employee(
        id=uuid.uuid4(), company_id=company_id, employee_id=f"PR1-{uuid.uuid4().hex[:4]}",
        first_name="A", last_name="One", personal_email=f"a_{uuid.uuid4().hex[:6]}@ex.com",
        phone="9876543210", department="Eng", designation="SDE", gender="MALE",
        joining_date=date(2024, 1, 1), status="ACTIVE", is_active=True,
    )
    e2 = Employee(
        id=uuid.uuid4(), company_id=company_id, employee_id=f"PR2-{uuid.uuid4().hex[:4]}",
        first_name="B", last_name="Two", personal_email=f"b_{uuid.uuid4().hex[:6]}@ex.com",
        phone="9876543211", department="Eng", designation="SDE", gender="FEMALE",
        joining_date=date(2024, 1, 1), status="ACTIVE", is_active=True,
    )
    db.add_all([c, other_c, maker, checker, cfg, bank_src, period])
    await db.flush()
    db.add_all([run, e1, e2])
    await db.flush()
    db.add_all([
        EmployeeBankAccount(
            id=uuid.uuid4(), employee_id=e1.id, account_holder_name="A One",
            bank_name="HDFC", account_number="111122223333", ifsc_code="HDFC0000111", is_primary=True,
        ),
        EmployeeBankAccount(
            id=uuid.uuid4(), employee_id=e2.id, account_holder_name="B Two",
            bank_name="ICICI", account_number="444455556666", ifsc_code="ICIC0000222", is_primary=True,
        ),
    ])
    for idx, emp_obj in enumerate((e1, e2), start=1):
        net_paise = 5_000_000 if idx == 1 else 4_000_000
        db.add(PayrollRunEmployee(
            id=uuid.uuid4(), run_id=run.id, company_id=company_id, employee_id=emp_obj.id,
            gross_earnings_paise=net_paise, total_deductions_paise=0, net_pay_paise=net_paise,
        ))
        db.add(Payslip(
            id=uuid.uuid4(), company_id=company_id, payroll_run_id=run.id, employee_id=emp_obj.id,
            payslip_number=f"PS-{uuid.uuid4().hex[:10]}", period_month=12, period_year=2026,
            total_days_in_month=31, paid_days=31, gross_earnings=net_paise / 100,
            total_deductions=0, net_pay=net_paise / 100, payment_status="PENDING",
        ))
    await db.commit()
    return company_id, other_company_id, maker_id, checker_id, bank_src.id, run.id, e1.id, e2.id


async def test_reconciliation_rejects_dup_utr_mismatch_cross_tenant_and_recovers_idempotently(pay_pg):
    cid, other_cid, maker_id, checker_id, src_id, run_id, e1_id, e2_id = await _seed_locked_run_for_payment(pay_pg)

    batch = await PaymentBatchService.create_batch_from_run(
        pay_pg, run_id=run_id, source_account_id=str(src_id), payment_mode="NEFT",
        user_id=maker_id, user_role="payroll_admin", company_id=cid,
    )
    await PaymentBatchService.validate_batch(pay_pg, batch.id, user_id=maker_id, company_id=cid)
    await PaymentBatchService.submit_for_approval(pay_pg, batch.id, user_id=maker_id, company_id=cid)
    await PaymentBatchService.approve_batch(pay_pg, batch.id, user_id=checker_id, user_role="finance_admin", company_id=cid)
    await PaymentBatchService.generate_bank_file(pay_pg, batch.id, file_format="HDFC_ENET_CSV", user_id=checker_id, company_id=cid)
    await PaymentBatchService.submit_batch(
        pay_pg, batch.id,
        bank_reference_number=f"BNK-{uuid.uuid4().hex[:8]}",
        submission_date=date(2026, 12, 31),
        user_id=checker_id, user_role="finance_admin", company_id=cid,
    )

    items = {
        it.employee_id: it
        for it in (await pay_pg.execute(select(PaymentBatchItem).where(PaymentBatchItem.batch_id == batch.id))).scalars().all()
    }
    it1, it2 = items[e1_id], items[e2_id]

    # 1) Cross-tenant bank feed tamper rejected (404)
    with pytest.raises(HTTPException) as err_tenant:
        await PaymentBatchService.reconcile_bank_feed(
            pay_pg, batch.id,
            [{"item_id": str(it1.id), "status": "PAID", "amount_paise": it1.amount_paise, "utr_number": "UTR-XT-1"}],
            allow_partial=True, company_id=other_cid, user_id=checker_id, user_role="finance_admin",
        )
    assert err_tenant.value.status_code == 404

    # 2) Duplicate UTR in same feed rejected (400 INVALID_BANK_FEED) without mutating items
    with pytest.raises(HTTPException) as err_dup:
        await PaymentBatchService.reconcile_bank_feed(
            pay_pg, batch.id,
            [
                {"item_id": str(it1.id), "status": "PAID", "amount_paise": it1.amount_paise, "utr_number": "UTR-SAME-01"},
                {"item_id": str(it2.id), "status": "PAID", "amount_paise": it2.amount_paise, "utr_number": "utr-same-01"},
            ],
            company_id=cid, user_id=checker_id, user_role="finance_admin",
        )
    assert err_dup.value.status_code == 400
    assert "duplicate UTR" in str(err_dup.value.detail)

    # 3) Amount mismatch rejected without partial commits
    with pytest.raises(HTTPException) as err_amt:
        await PaymentBatchService.reconcile_bank_feed(
            pay_pg, batch.id,
            [
                {"item_id": str(it1.id), "status": "PAID", "amount_paise": it1.amount_paise + 1, "utr_number": "UTR-OK-1"},
                {"item_id": str(it2.id), "status": "FAILED", "amount_paise": it2.amount_paise, "reason": "IFSC_INVALID"},
            ],
            company_id=cid, user_id=checker_id, user_role="finance_admin",
        )
    assert err_amt.value.status_code == 400
    assert "amount mismatch" in str(err_amt.value.detail)

    # 4) Valid partial feed: e1 PAID (with unique UTR), e2 FAILED -> spawns linked RP re-payout batch
    ok_utr = f"UTR-OK-{uuid.uuid4().hex[:8]}"
    recon = await PaymentBatchService.reconcile_bank_feed(
        pay_pg, batch.id,
        [
            {"item_id": str(it1.id), "status": "PAID", "amount_paise": it1.amount_paise, "utr_number": ok_utr},
            {"item_id": str(it2.id), "status": "FAILED", "amount_paise": it2.amount_paise, "reason": "INVALID_IFSC"},
        ],
        company_id=cid, user_id=checker_id, user_role="finance_admin",
    )
    assert recon["paid_count"] == 1
    assert recon["failed_count"] == 1
    retry_id = recon.get("repayout_batch_id")
    assert retry_id is not None

    # 5) Replaying identical bank feed is idempotent and returns the same repayout batch without duplicating transactions
    replay = await PaymentBatchService.reconcile_bank_feed(
        pay_pg, batch.id,
        [
            {"item_id": str(it1.id), "status": "PAID", "amount_paise": it1.amount_paise, "utr_number": ok_utr},
            {"item_id": str(it2.id), "status": "FAILED", "amount_paise": it2.amount_paise, "reason": "INVALID_IFSC"},
        ],
        company_id=cid, user_id=checker_id, user_role="finance_admin",
    )
    assert replay["repayout_batch_id"] == retry_id

    # 6) Conflicting feed trying to flip PAID item back to FAILED is rejected (400 INVALID_BANK_FEED)
    with pytest.raises(HTTPException) as err_flip:
        await PaymentBatchService.reconcile_bank_feed(
            pay_pg, batch.id,
            [{"item_id": str(it1.id), "status": "FAILED", "amount_paise": it1.amount_paise, "reason": "REVERSAL"}],
            allow_partial=True, company_id=cid, user_id=checker_id, user_role="finance_admin",
        )
    assert err_flip.value.status_code == 400
    assert "paid payout cannot be changed" in str(err_flip.value.detail)

    # 7) Calling retry_failed_items again returns the exact same idempotent replacement batch without duplicating items
    retry_again = await PaymentBatchService.retry_failed_items(
        pay_pg, batch.id, reason="Retry invalid IFSC", user_id=checker_id, user_role="finance_admin", company_id=cid,
    )
    assert str(retry_again.id) == str(retry_id)
    assert await pay_pg.scalar(select(func.count(PaymentBatchItem.id)).where(PaymentBatchItem.batch_id == retry_again.id)) == 1
    assert await pay_pg.scalar(select(func.count(PayrollPaymentTransaction.id)).where(PayrollPaymentTransaction.payment_batch_id == batch.id)) == 2
