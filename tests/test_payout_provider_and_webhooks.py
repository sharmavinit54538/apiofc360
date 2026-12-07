"""PostgreSQL regression tests confirming Bank-File-Only Payroll Disbursement,
safe retirement of direct RazorpayX PSP endpoints/webhooks, and preservation of historical records.
"""

from datetime import date
import os
import uuid

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app import main as main_mod
from app.core.security import create_access_token
from app.db import database as db_mod
from app.db.database import get_db_session
from app.main import create_app
from app.models.payroll import PayrollAuditLog, Payslip
from app.models.payroll_models import (
    PaymentBatchItem,
    PayrollPaymentTransaction,
    PayoutWebhookEvent,
)
from app.services.payroll.payment_batch_service import PaymentBatchService
from app.services.payroll.payout_provider_adapter import (
    BankFilePayoutAdapter,
    get_payout_adapter,
    mask_account_number,
)
from payroll_disposable_guard import require_disposable_postgres
from test_payment_reconciliation_recovery import _seed_locked_run_for_payment

pytestmark = pytest.mark.asyncio
TEST_DATABASE_URL = os.getenv("PAYROLL_POSTGRES_TEST_URL")


async def test_bank_file_only_adapter_and_retired_psp_rejected():
    """Active disbursement mode is BANK_FILE only with zero external PSP credential requirements."""
    bank_cap = BankFilePayoutAdapter().capability()
    assert bank_cap.provider_code == "BANK_FILE"
    assert bank_cap.mode == "BANK_FILE"
    assert bank_cap.enabled is True
    assert bank_cap.requires_external_credentials is False
    assert bank_cap.credential_configured is True
    assert bank_cap.missing_requirements == ()
    assert get_payout_adapter("BANK_FILE").provider_code == "BANK_FILE"
    assert mask_account_number("50200011223344") == "**********3344"

    with pytest.raises(HTTPException) as err_psp:
        get_payout_adapter("RAZORPAYX")
    assert err_psp.value.status_code == 410
    assert "DIRECT_PSP_PAYOUT_RETIRED" in str(err_psp.value.detail)


async def test_retired_psp_endpoints_capabilities_and_historical_preservation_pg(monkeypatch):
    """Verify retired PSP endpoints, bank-file export across all bank formats, and historical data safety."""
    if not TEST_DATABASE_URL:
        pytest.skip("PAYROLL_POSTGRES_TEST_URL is required")
    url = require_disposable_postgres(TEST_DATABASE_URL, os.getenv("PAYROLL_TEST_DISPOSABLE"))
    engine = create_async_engine(url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_db():
        async with factory() as session:
            yield session

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "AsyncSessionLocal", factory)
    monkeypatch.setattr(main_mod, "engine", engine)

    async with factory() as db:
        assert await db.scalar(text("SELECT current_database()")) == url.database
        cid, _other_cid, maker_id, checker_id, src_id, run_id, e1_id, e2_id = await _seed_locked_run_for_payment(db)
        batch = await PaymentBatchService.create_batch_from_run(
            db, run_id=run_id, source_account_id=str(src_id), payment_mode="NEFT",
            user_id=maker_id, user_role="payroll_admin", company_id=cid,
        )
        await PaymentBatchService.validate_batch(db, batch.id, user_id=maker_id, company_id=cid)
        await PaymentBatchService.submit_for_approval(db, batch.id, user_id=maker_id, company_id=cid)
        await PaymentBatchService.approve_batch(
            db, batch.id, user_id=checker_id, user_role="finance_admin", company_id=cid
        )

        # Preserve & test read safety of legacy historical records (UNKNOWN item + archived webhook row)
        items = {
            it.employee_id: it
            for it in (await db.execute(select(PaymentBatchItem).where(PaymentBatchItem.batch_id == batch.id))).scalars().all()
        }
        it1, it2 = items[e1_id], items[e2_id]

        archive_evt = PayoutWebhookEvent(
            id=uuid.uuid4(),
            provider="RAZORPAYX",
            event_id=f"hist_{uuid.uuid4().hex[:12]}",
            event_type="payout.processed",
            company_id=cid,
            batch_id=batch.id,
            item_id=it1.id,
            provider_payout_id=f"pout_hist_{it1.id.hex[:8]}",
            utr_number=f"HISTUTR{uuid.uuid4().hex[:6].upper()}",
            amount_paise=int(it1.amount_paise),
            signature_valid=True,
            payload_sha256="0" * 64,
            status="PROCESSED",
            processing_note="Historical pre-retirement record preserved",
        )
        db.add(archive_evt)
        await db.commit()

        # Generate all 4 corporate bank formats cleanly
        for fmt in ("ICICI_CORPORATE_CSV", "HDFC_ENET_CSV", "SBI_CMP_TXT", "GENERIC_NEFT_RTGS_CSV"):
            bf = await PaymentBatchService.generate_bank_file(
                db, batch.id, file_format=fmt, user_id=maker_id, user_role="payroll_admin", company_id=cid
            )
            assert bf.file_size_bytes > 0

        await PaymentBatchService.submit_batch(
            db, batch.id,
            bank_reference_number=f"BNK-{uuid.uuid4().hex[:8]}",
            submission_date=date(2026, 12, 31),
            user_id=maker_id, user_role="payroll_admin", company_id=cid,
        )

    app = create_app()
    app.dependency_overrides[get_db_session] = _override_db
    maker_tok = create_access_token(str(maker_id), claims={"company_id": str(cid), "role": "payroll_admin"})
    checker_tok = create_access_token(str(checker_id), claims={"company_id": str(cid), "role": "finance_admin"})

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Capabilities advertises BANK_FILE only (no RAZORPAYX)
            r_cap = await client.get(
                "/api/v2/payroll/payment-batches/capabilities",
                headers={"Authorization": f"Bearer {maker_tok}"},
            )
            assert r_cap.status_code == 200
            caps = r_cap.json()["data"]
            assert [c["provider_code"] for c in caps] == ["BANK_FILE"]
            assert caps[0]["enabled"] is True
            assert caps[0]["requires_external_credentials"] is False

            # 2. Retired PSP endpoints fail cleanly (410 Gone)
            r_disp = await client.post(
                f"/api/v2/payroll/payment-batches/{batch.id}/dispatch-psp",
                headers={"Authorization": f"Bearer {maker_tok}"},
            )
            assert r_disp.status_code == 410
            assert "DIRECT_PSP_PAYOUT_RETIRED" in str(r_disp.json())

            r_sync = await client.post(
                f"/api/v2/payroll/payment-batches/{batch.id}/sync-psp-status",
                headers={"Authorization": f"Bearer {checker_tok}"},
            )
            assert r_sync.status_code == 410
            assert "DIRECT_PSP_PAYOUT_RETIRED" in str(r_sync.json())

            # 3. Unauthenticated PSP webhook route is completely removed (404)
            r_wh = await client.post(
                "/api/v2/payroll/payment-batches/webhooks/razorpayx",
                json={"event": "payout.processed"},
            )
            assert r_wh.status_code == 404
    finally:
        app.dependency_overrides.clear()

    async with factory() as db:
        # 4. Legacy UNKNOWN item state remains protected from blind retries until bank/UTR reconciliation
        await PaymentBatchService.record_payment_results(
            db, batch.id,
            results=[{"item_id": str(it2.id), "status": "UNKNOWN", "amount_paise": int(it2.amount_paise), "reason": "Legacy ambiguous bank response"}],
            allow_partial=True, user_id=checker_id, user_role="finance_admin", company_id=cid,
        )
        with pytest.raises(HTTPException) as err_unk:
            await PaymentBatchService.retry_item(
                db, batch.id, it2.id, reason="Blind retry", user_id=checker_id, user_role="finance_admin", company_id=cid
            )
        assert err_unk.value.status_code == 409
        assert "PAYOUT_STATUS_UNKNOWN" in str(err_unk.value.detail)

        # 5. Reconcile via bank statement / UTR feed -> Paid payslips & transaction ledger updated atomically
        utr1 = f"UTRBANK{uuid.uuid4().hex[:8].upper()}"
        utr2 = f"UTRBANK{uuid.uuid4().hex[:8].upper()}"
        recon = await PaymentBatchService.reconcile_bank_feed(
            db, batch.id,
            [
                {"item_id": str(it1.id), "status": "PAID", "amount_paise": int(it1.amount_paise), "utr_number": utr1},
                {"item_id": str(it2.id), "status": "PAID", "amount_paise": int(it2.amount_paise), "utr_number": utr2},
            ],
            company_id=cid, user_id=checker_id, user_role="finance_admin",
        )
        assert recon["paid_count"] == 2
        assert recon["failed_count"] == 0

        # 6. Historical webhook archive row, audit logs, payslips, and payment transactions remain intact (no duplicate PAID rows)
        assert await db.scalar(select(func.count(PayoutWebhookEvent.id)).where(PayoutWebhookEvent.batch_id == batch.id)) == 1
        assert await db.scalar(
            select(func.count(PayrollPaymentTransaction.id)).where(
                PayrollPaymentTransaction.payment_batch_id == batch.id,
                PayrollPaymentTransaction.status == "PAID",
            )
        ) == 2
        assert await db.scalar(
            select(func.sum(PayrollPaymentTransaction.paid_amount_paise)).where(
                PayrollPaymentTransaction.payment_batch_id == batch.id,
                PayrollPaymentTransaction.status == "PAID",
            )
        ) == int(it1.amount_paise) + int(it2.amount_paise)
        assert await db.scalar(select(func.count(PayrollPaymentTransaction.id)).where(PayrollPaymentTransaction.payment_batch_id == batch.id)) == 3
        assert await db.scalar(select(func.count(Payslip.id)).where(Payslip.payroll_run_id == run_id, Payslip.payment_status == "PAID")) == 2
        assert await db.scalar(select(func.count(PayrollAuditLog.id)).where(PayrollAuditLog.entity_id == batch.id)) >= 4

    await engine.dispose()
