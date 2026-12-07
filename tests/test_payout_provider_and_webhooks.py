"""PostgreSQL tests for Task 02 PayoutProviderAdapter, UNKNOWN state guard, and Signed Webhook Replay Protection."""

from datetime import date
import hashlib
import hmac
import json
import os
import uuid

from fastapi import HTTPException
import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.payroll_models import (
    PaymentBatchItem,
    PayrollPaymentTransaction,
    PayoutWebhookEvent,
)
from app.services.payroll.payment_batch_service import PaymentBatchService
from app.services.payroll.payout_provider_adapter import (
    BankFilePayoutAdapter,
    RazorpayXPayoutAdapter,
    get_payout_adapter,
    mask_account_number,
    sanitize_provider_message,
)
from payroll_disposable_guard import require_disposable_postgres
from test_payment_reconciliation_recovery import _seed_locked_run_for_payment

pytestmark = pytest.mark.asyncio
TEST_DATABASE_URL = os.getenv("PAYROLL_POSTGRES_TEST_URL")


@pytest.fixture
async def psp_pg():
    if not TEST_DATABASE_URL:
        pytest.skip("PAYROLL_POSTGRES_TEST_URL is required")
    url = require_disposable_postgres(TEST_DATABASE_URL, os.getenv("PAYROLL_TEST_DISPOSABLE"))
    engine = create_async_engine(url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        assert await session.scalar(text("SELECT current_database()")) == url.database
        yield session
    await engine.dispose()


async def _prepare_approved_batch(db):
    cid, other_cid, maker_id, checker_id, src_id, run_id, e1_id, e2_id = await _seed_locked_run_for_payment(db)
    batch = await PaymentBatchService.create_batch_from_run(
        db, run_id=run_id, source_account_id=str(src_id), payment_mode="NEFT",
        user_id=maker_id, user_role="payroll_admin", company_id=cid,
    )
    await PaymentBatchService.validate_batch(db, batch.id, user_id=maker_id, company_id=cid)
    await PaymentBatchService.submit_for_approval(db, batch.id, user_id=maker_id, company_id=cid)
    await PaymentBatchService.approve_batch(db, batch.id, user_id=checker_id, user_role="finance_admin", company_id=cid)
    items = {
        it.employee_id: it
        for it in (await db.execute(select(PaymentBatchItem).where(PaymentBatchItem.batch_id == batch.id))).scalars().all()
    }
    return cid, other_cid, maker_id, checker_id, batch, items[e1_id], items[e2_id]


async def test_psp_disabled_by_default_and_capabilities_honest():
    bank_cap = BankFilePayoutAdapter().capability()
    assert bank_cap.enabled is True and bank_cap.mode == "BANK_FILE"

    psp_default = RazorpayXPayoutAdapter(key_id="", key_secret="", source_account_number="", enabled=False)
    cap = psp_default.capability()
    assert cap.enabled is False
    assert cap.credential_configured is False
    assert "RAZORPAYX_KEY_ID" in cap.missing_requirements
    with pytest.raises(HTTPException) as exc:
        await psp_default.initiate_payout(
            company_id="c", batch_id="b", item_id="i", employee_id="e",
            account_holder_name="Test", account_number="1234567890", ifsc_code="HDFC0000111",
            amount_paise=10000, payment_mode="NEFT", idempotency_key="idem-1", narration="SAL",
        )
    assert exc.value.status_code == 503
    assert mask_account_number("50200011223344") == "**********3344"
    assert "SecretKeyXYZ" not in sanitize_provider_message("Authorization failed SecretKeyXYZ", "SecretKeyXYZ")


async def test_psp_unknown_timeout_blocks_retry_until_sync_and_signed_webhook_replay(psp_pg):
    cid, other_cid, maker_id, checker_id, batch, it1, it2 = await _prepare_approved_batch(psp_pg)
    webhook_secret = "whsec_unit_test_secret_987654"
    call_seq = {"payouts": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/contacts"):
            return httpx.Response(200, json={"id": "cont_test_1"})
        if request.method == "POST" and request.url.path.endswith("/fund_accounts"):
            return httpx.Response(200, json={"id": "fa_test_1"})
        if request.method == "POST" and request.url.path.endswith("/payouts"):
            call_seq["payouts"] += 1
            body = json.loads(request.content.decode("utf-8"))
            ref_id = body["reference_id"]
            if ref_id == str(it1.id)[:40]:
                # Queued payout processed later via signed webhook
                return httpx.Response(200, json={"id": f"pout_{it1.id.hex[:10]}", "status": "queued"})
            # Network timeout on second employee -> MUST become UNKNOWN!
            raise httpx.ReadTimeout("PSP gateway read timeout", request=request)
        if request.method == "GET" and "/payouts/" in request.url.path:
            pid = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"id": pid, "status": "failed", "amount": it2.amount_paise, "status_details": {"reason": "IFSC_INVALID", "description": "Bad IFSC"}})
        return httpx.Response(404)

    adapter = RazorpayXPayoutAdapter(
        key_id="rzp_test_unit_key",
        key_secret="rzp_test_unit_secret",
        source_account_number="2323230011223344",
        webhook_secret=webhook_secret,
        enabled=True,
        transport=httpx.MockTransport(handler),
    )

    disp = await PaymentBatchService.dispatch_via_provider(
        psp_pg, batch.id, company_id=cid, user_id=checker_id, user_role="finance_admin", adapter=adapter
    )
    assert disp["dispatched_count"] == 2
    assert disp["unknown_count"] == 1

    await psp_pg.refresh(it1)
    await psp_pg.refresh(it2)
    assert it1.status == "PROCESSING"
    assert it2.status == "UNKNOWN"

    # Retrying UNKNOWN item or issuing repayout batch MUST be blocked (409)
    with pytest.raises(HTTPException) as err_unknown_retry:
        await PaymentBatchService.retry_item(
            psp_pg, batch.id, it2.id, reason="Try again", user_id=checker_id, user_role="finance_admin", company_id=cid
        )
    assert err_unknown_retry.value.status_code == 409
    assert "PAYOUT_STATUS_UNKNOWN" in str(err_unknown_retry.value.detail)

    with pytest.raises(HTTPException) as err_unknown_batch:
        await PaymentBatchService.retry_failed_items(
            psp_pg, batch.id, reason="Repayout", user_id=checker_id, user_role="finance_admin", company_id=cid
        )
    assert err_unknown_batch.value.status_code == 409

    # Batch reconciliation must ALSO fail while PROCESSING / UNKNOWN items remain
    with pytest.raises(HTTPException) as err_recon_incomplete:
        await PaymentBatchService.reconcile_batch(
            psp_pg, batch.id, user_id=checker_id, user_role="finance_admin", company_id=cid
        )
    assert err_recon_incomplete.value.status_code == 409

    # Signed webhook verification + settlement of it1
    utr_1 = f"UTRPSP{uuid.uuid4().hex[:8].upper()}"
    wh_payload = {
        "event": "payout.processed",
        "event_id": f"evt_{uuid.uuid4().hex[:10]}",
        "payload": {
            "payout": {
                "entity": {
                    "id": it1.provider_payout_id,
                    "reference_id": str(it1.id),
                    "status": "processed",
                    "amount": it1.amount_paise,
                    "utr": utr_1,
                    "notes": {"company_id": str(cid), "batch_id": str(batch.id), "item_id": str(it1.id)},
                }
            }
        },
    }
    raw_wh = json.dumps(wh_payload).encode("utf-8")
    bad_sig = "deadbeef"
    with pytest.raises(HTTPException) as err_sig:
        await PaymentBatchService.process_provider_webhook(
            psp_pg, provider_code="RAZORPAYX", raw_body=raw_wh, signature=bad_sig, adapter=adapter
        )
    assert err_sig.value.status_code == 401

    good_sig = hmac.new(webhook_secret.encode("utf-8"), raw_wh, hashlib.sha256).hexdigest()
    res_wh = await PaymentBatchService.process_provider_webhook(
        psp_pg, provider_code="RAZORPAYX", raw_body=raw_wh, signature=good_sig, adapter=adapter
    )
    assert res_wh["duplicate"] is False and res_wh["status"] == "PAID"

    # Replaying identical webhook must deduplicate cleanly without mutating counts
    res_dup = await PaymentBatchService.process_provider_webhook(
        psp_pg, provider_code="RAZORPAYX", raw_body=raw_wh, signature=good_sig, adapter=adapter
    )
    assert res_dup["duplicate"] is True
    assert await psp_pg.scalar(select(func.count(PayoutWebhookEvent.id)).where(PayoutWebhookEvent.batch_id == batch.id)) == 1

    # Reconciling UNKNOWN it2 via provider status sync / manual feed unblocks retry
    it2.provider_payout_id = f"pout_{it2.id.hex[:10]}"
    await psp_pg.commit()
    sync_res = await PaymentBatchService.sync_provider_payout_statuses(
        psp_pg, batch.id, company_id=cid, user_id=checker_id, user_role="finance_admin", adapter=adapter
    )
    assert sync_res["failed_count"] == 1 and sync_res["paid_count"] == 1

    # Now retry_failed_items succeeds idempotently on confirmed FAILED item
    repayout = await PaymentBatchService.retry_failed_items(
        psp_pg, batch.id, reason="Confirmed bad IFSC", user_id=checker_id, user_role="finance_admin", company_id=cid
    )
    assert repayout.retry_of_batch_id == batch.id
    assert get_payout_adapter("BANK_FILE").provider_code == "BANK_FILE"
