"""Durable Razorpay webhook ingestion, deduplication, retry, DLQ, and event processor."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from typing import Any, Dict, Optional, Tuple
import uuid

from fastapi import status
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppException
from app.models.billing import (
    BillingCheckoutSession,
    BillingCreditNote,
    BillingDispute,
    BillingInvoice,
    BillingOrder,
    BillingPayment,
    BillingPaymentAttempt,
    BillingPaymentStatus,
    BillingPlan,
    BillingRefund,
    BillingSubscription,
    BillingSubscriptionEvent,
    BillingSubscriptionStatus,
    BillingWebhookEvent,
    RefundStatus,
    WebhookEventStatus,
)
from app.models.company import Company
from app.services.billing_notification_service import send_billing_email
from app.services.billing_service import (
    _active_mode,
    _transition_subscription,
    _validate_provider_payment_for_ledger,
    apply_processed_refund_effects,
    finalize_captured_payment,
    record_billing_audit,
)
from app.services.entitlement_service import sync_company_entitlements
from app.services.gst_invoice_service import format_inr
from app.services.razorpay_service import razorpay_service

logger = logging.getLogger(__name__)

SUPPORTED_WEBHOOK_EVENTS = {
    "payment.authorized",
    "payment.captured",
    "payment.failed",
    "order.paid",
    "refund.created",
    "refund.processed",
    "refund.failed",
    "subscription.authenticated",
    "subscription.activated",
    "subscription.charged",
    "subscription.pending",
    "subscription.halted",
    "subscription.paused",
    "subscription.resumed",
    "subscription.cancelled",
    "subscription.completed",
    "subscription.updated",
    "payment.dispute.created",
    "payment.dispute.won",
    "payment.dispute.lost",
    "payment.dispute.closed",
}

_PAYMENT_RANK = {
    BillingPaymentStatus.CREATED.value: 1,
    BillingPaymentStatus.FAILED.value: 1,
    BillingPaymentStatus.AUTHORIZED.value: 2,
    BillingPaymentStatus.CAPTURED.value: 3,
    BillingPaymentStatus.PARTIALLY_REFUNDED.value: 4,
    BillingPaymentStatus.REFUNDED.value: 5,
}


async def ingest_razorpay_webhook(
    session: AsyncSession,
    *,
    body_bytes: bytes,
    signature_header: Optional[str],
    event_id_header: Optional[str],
    headers_subset: Optional[Dict[str, str]] = None,
) -> Tuple[BillingWebhookEvent, bool]:
    """Verify signature, deduplicate by X-Razorpay-Event-Id, and durably persist raw webhook event.

    Returns (event_record, is_duplicate).
    """
    if not signature_header:
        raise AppException(message="Missing X-Razorpay-Signature header.", status_code=400, code="MISSING_WEBHOOK_SIGNATURE")

    if not razorpay_service.verify_webhook_signature(body_bytes, signature_header):
        raise AppException(message="Invalid webhook signature.", status_code=400, code="INVALID_WEBHOOK_SIGNATURE")

    try:
        payload = json.loads(body_bytes.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Webhook payload must be a JSON object.")
    except Exception as exc:
        raise AppException(message="Invalid webhook JSON payload.", status_code=400, code="INVALID_WEBHOOK_JSON") from exc

    payload_hash = hashlib.sha256(body_bytes).hexdigest()
    event_id = (event_id_header or "").strip()[:128] or payload_hash
    event_type = str(payload.get("event") or "").strip()[:80]
    if not event_type:
        raise AppException(message="Webhook payload missing 'event' field.", status_code=400, code="MISSING_WEBHOOK_EVENT")

    entity_bag = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    pay_entity = (entity_bag.get("payment") or {}).get("entity") or {}
    ord_entity = (entity_bag.get("order") or {}).get("entity") or {}
    ref_entity = (entity_bag.get("refund") or {}).get("entity") or {}
    sub_entity = (entity_bag.get("subscription") or {}).get("entity") or {}
    disp_entity = (entity_bag.get("dispute") or {}).get("entity") or {}

    rzp_order_id = pay_entity.get("order_id") or ord_entity.get("id")
    rzp_payment_id = pay_entity.get("id") or ref_entity.get("payment_id") or disp_entity.get("payment_id")
    rzp_sub_id = sub_entity.get("id") or pay_entity.get("subscription_id")
    rzp_refund_id = ref_entity.get("id")

    # Deduplicate by x-razorpay-event-id if supplied
    if event_id:
        existing = (
            await session.execute(
                select(BillingWebhookEvent).where(
                    BillingWebhookEvent.provider == "razorpay",
                    BillingWebhookEvent.event_id == event_id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing, True

    # Resolve tenant company_id if known locally
    company_id: Optional[uuid.UUID] = None
    mode = _active_mode()
    if rzp_order_id:
        p = (await session.execute(select(BillingPayment).where(BillingPayment.razorpay_order_id == rzp_order_id))).scalars().first()
        if p:
            company_id = p.company_id
            mode = p.gateway_mode
    if company_id is None and rzp_payment_id:
        p = (await session.execute(select(BillingPayment).where(BillingPayment.razorpay_payment_id == rzp_payment_id))).scalars().first()
        if p:
            company_id = p.company_id
            mode = p.gateway_mode
    if rzp_sub_id:
        s = (await session.execute(select(BillingSubscription).where(BillingSubscription.razorpay_subscription_id == rzp_sub_id))).scalars().first()
        if s:
            company_id = s.company_id
            mode = s.gateway_mode
        else:
            cs = (await session.execute(select(BillingCheckoutSession).where(BillingCheckoutSession.razorpay_subscription_id == rzp_sub_id))).scalars().first()
            if cs:
                company_id = cs.company_id
                mode = cs.gateway_mode

    if mode != _active_mode():
        raise AppException(message="Gateway mode mismatch.", status_code=409, code="GATEWAY_MODE_MISMATCH")
    safe_headers = {
        k.lower(): v
        for k, v in (headers_subset or {}).items()
        if k.lower() in {"x-razorpay-event-id", "content-type", "user-agent"}
    }

    event_row = BillingWebhookEvent(
        company_id=company_id,
        gateway_mode=mode,
        provider="razorpay",
        event_id=event_id,
        payload_hash=payload_hash,
        event_type=event_type,
        razorpay_order_id=rzp_order_id,
        razorpay_payment_id=rzp_payment_id,
        razorpay_subscription_id=rzp_sub_id,
        razorpay_refund_id=rzp_refund_id,
        signature_verified=True,
        raw_headers_json=safe_headers,
        raw_payload_json=payload,
        status=WebhookEventStatus.RECEIVED.value if event_type in SUPPORTED_WEBHOOK_EVENTS else WebhookEventStatus.IGNORED.value,
        attempt_count=0,
        max_attempts=5,
        processing_log_json=[{"at": datetime.now(timezone.utc).isoformat(), "status": "RECEIVED"}],
    )
    session.add(event_row)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        if event_id:
            existing = (
                await session.execute(
                    select(BillingWebhookEvent).where(
                        BillingWebhookEvent.provider == "razorpay",
                        BillingWebhookEvent.event_id == event_id,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return existing, True
        raise
    await session.refresh(event_row)
    return event_row, False


async def process_webhook_event(session: AsyncSession, event_id_uuid: uuid.UUID) -> BillingWebhookEvent:
    """Idempotently process a persisted BillingWebhookEvent with row lock, backoff retry, and DLQ."""
    event = (
        await session.execute(
            select(BillingWebhookEvent)
            .where(BillingWebhookEvent.id == event_id_uuid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if event is None:
        raise AppException(message="Webhook event not found.", status_code=404, code="WEBHOOK_EVENT_NOT_FOUND")

    if event.status in {WebhookEventStatus.PROCESSED.value, WebhookEventStatus.IGNORED.value}:
        return event

    if not event.signature_verified:
        event.status = WebhookEventStatus.DEAD_LETTER.value
        event.last_error = "Refusing to process unverified webhook event."
        await session.commit()
        return event

    event.status = WebhookEventStatus.PROCESSING.value
    event.attempt_count = int(event.attempt_count or 0) + 1
    logs = list(event.processing_log_json or [])

    try:
        if event.gateway_mode != _active_mode():
            raise ValueError("Gateway mode mismatch")
        await _dispatch_verified_event(session, event)
        event.status = WebhookEventStatus.PROCESSED.value
        event.processed_at = datetime.now(timezone.utc)
        event.last_error = None
        event.next_retry_at = None
        logs.append({"at": event.processed_at.isoformat(), "attempt": event.attempt_count, "status": "PROCESSED"})
        event.processing_log_json = logs[-25:]
        await session.commit()
        return event
    except Exception as exc:
        await session.rollback()
        # Re-acquire lock cleanly after rollback to persist retry/DLQ state
        event = (
            await session.execute(
                select(BillingWebhookEvent)
                .where(BillingWebhookEvent.id == event_id_uuid)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        now = datetime.now(timezone.utc)
        if event.status in {"PROCESSED", "DEAD_LETTER", "IGNORED"}:
            return event
        event.attempt_count += 1
        err_msg = type(exc).__name__
        event.last_error = err_msg
        if event.attempt_count >= event.max_attempts:
            event.status = WebhookEventStatus.DEAD_LETTER.value
            event.next_retry_at = None
        else:
            backoff_seconds = min(3600, 30 * (2 ** max(0, event.attempt_count - 1)))
            event.status = WebhookEventStatus.RETRY_SCHEDULED.value
            event.next_retry_at = now + timedelta(seconds=backoff_seconds)
        logs = list(event.processing_log_json or [])
        logs.append({"at": now.isoformat(), "attempt": event.attempt_count, "status": event.status, "error": err_msg})
        event.processing_log_json = logs[-25:]
        await session.commit()
        logger.error("Webhook processing error event=%s attempt=%d status=%s err=%s", event.id, event.attempt_count, event.status, err_msg)
        return event


async def _find_payment_for_event(session: AsyncSession, event: BillingWebhookEvent) -> Optional[BillingPayment]:
    clauses = []
    if event.razorpay_order_id:
        clauses.append(BillingPayment.razorpay_order_id == event.razorpay_order_id)
    if event.razorpay_payment_id:
        clauses.append(BillingPayment.razorpay_payment_id == event.razorpay_payment_id)
    if not clauses:
        return None
    return (
        await session.execute(
            select(BillingPayment)
            .where(BillingPayment.gateway_mode == event.gateway_mode, or_(*clauses))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()


async def _dispatch_verified_event(session: AsyncSession, event: BillingWebhookEvent) -> None:
    payload = event.raw_payload_json or {}
    entity_bag = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    pay_entity = (entity_bag.get("payment") or {}).get("entity") or {}
    ref_entity = (entity_bag.get("refund") or {}).get("entity") or {}
    sub_entity = (entity_bag.get("subscription") or {}).get("entity") or {}
    disp_entity = (entity_bag.get("dispute") or {}).get("entity") or {}
    event_type = event.event_type
    created_at_ts = payload.get("created_at")

    if event_type == "payment.authorized":
        payment = await _find_payment_for_event(session, event)
        if payment is None:
            return
        event.company_id = payment.company_id
        if _PAYMENT_RANK.get(payment.status, 0) < _PAYMENT_RANK[BillingPaymentStatus.AUTHORIZED.value]:
            payment.razorpay_payment_id = pay_entity.get("id") or payment.razorpay_payment_id
            payment.status = BillingPaymentStatus.AUTHORIZED.value
            payment.method = pay_entity.get("method") or payment.method
            payment.method_details_json = razorpay_service.sanitize_payment_method_details(pay_entity)
            payment.authorized_at = datetime.now(timezone.utc)
        session.add(
            BillingPaymentAttempt(
                company_id=payment.company_id,
                checkout_session_id=payment.checkout_session_id,
                order_id=payment.order_id,
                payment_id=payment.id,
                status=BillingPaymentStatus.AUTHORIZED.value,
                source="webhook",
                provider_payload_json=pay_entity,
            )
        )
        return

    if event_type in {"payment.captured", "order.paid"}:
        payment = await _find_payment_for_event(session, event)
        if payment is None:
            # Recurring invoice charge may create a new BillingPayment when razorpay_subscription_id matches
            if event.razorpay_subscription_id:
                payment = await _ensure_recurring_payment_from_webhook(session, event, pay_entity)
            if payment is None:
                raise ValueError("Unmatched capture")
        event.company_id = payment.company_id
        if not pay_entity and event.razorpay_order_id:
            candidates = [p for p in await razorpay_service.fetch_order_payments_async(event.razorpay_order_id)
                          if p.get("status") == "captured"]
            if len(candidates) != 1:
                raise ValueError("Missing unique capture")
            pay_entity = candidates[0]
        rzp_pid = str(pay_entity.get("id") or "")
        problem = _validate_provider_payment_for_ledger(payment, pay_entity, rzp_pid)
        if problem:
            raise ValueError(problem)
        await finalize_captured_payment(
            session,
            payment=payment,
            provider_payment=pay_entity,
            source="signed_webhook",
            event_time=created_at_ts,
        )
        return

    if event_type == "payment.failed":
        payment = await _find_payment_for_event(session, event)
        if payment is None:
            return
        event.company_id = payment.company_id
        if _PAYMENT_RANK.get(payment.status, 0) < _PAYMENT_RANK[BillingPaymentStatus.CAPTURED.value]:
            payment.razorpay_payment_id = pay_entity.get("id") or payment.razorpay_payment_id
            payment.status = BillingPaymentStatus.FAILED.value
            payment.failure_code = pay_entity.get("error_code")
            payment.failure_reason = pay_entity.get("error_description") or "Payment failed at gateway."
            payment.provider_payload_json = pay_entity
            await send_billing_email(
                session,
                company_id=payment.company_id,
                event_type="payment_failed",
                dedupe_key=f"payment_failed:{payment.id}:{payment.razorpay_payment_id or 'err'}",
                context={
                    "plan_name": "OFC360 Subscription",
                    "amount_formatted": format_inr(payment.amount_paise),
                    "failure_reason": payment.failure_reason,
                },
                gateway_mode=payment.gateway_mode,
            )
        session.add(
            BillingPaymentAttempt(
                company_id=payment.company_id,
                checkout_session_id=payment.checkout_session_id,
                order_id=payment.order_id,
                payment_id=payment.id,
                status=BillingPaymentStatus.FAILED.value,
                error_code=pay_entity.get("error_code"),
                error_description=pay_entity.get("error_description"),
                source="webhook",
                provider_payload_json=pay_entity,
            )
        )
        return

    if event_type in {"refund.created", "refund.processed", "refund.failed"}:
        rzp_refund_id = str(ref_entity.get("id") or "")
        rzp_pay_id = str(ref_entity.get("payment_id") or "")
        amount_paise = ref_entity.get("amount")
        payment = await _find_payment_for_event(session, event)
        if payment is None:
            return
        event.company_id = payment.company_id
        if not rzp_refund_id or isinstance(amount_paise, bool) or not isinstance(amount_paise, int) or amount_paise <= 0:
            raise ValueError("Invalid refund webhook entity.")
        if (payment.status not in {"CAPTURED", "PARTIALLY_REFUNDED", "REFUNDED"}
                or payment.razorpay_payment_id != rzp_pay_id or ref_entity.get("currency") != payment.currency):
            raise ValueError("Refund awaiting matching capture")
        if amount_paise > payment.amount_paise:
            raise ValueError("Webhook refund amount exceeds captured payment amount.")

        refund_row = (
            await session.execute(
                select(BillingRefund).where(BillingRefund.razorpay_refund_id == rzp_refund_id).with_for_update()
            )
        ).scalar_one_or_none()
        invoice = (
            await session.execute(select(BillingInvoice).where(BillingInvoice.payment_id == payment.id))
        ).scalar_one_or_none()

        target_status = (
            RefundStatus.PROCESSED.value
            if event_type == "refund.processed" and ref_entity.get("status") == "processed"
            else (RefundStatus.FAILED.value if event_type == "refund.failed" else RefundStatus.PENDING.value)
        )
        if refund_row is None and ref_entity.get("receipt"):
            refund_row = await session.scalar(select(BillingRefund).where(
                BillingRefund.payment_id == payment.id, BillingRefund.razorpay_refund_id.is_(None),
                BillingRefund.provider_payload_json["receipt"].as_string() == ref_entity["receipt"]).with_for_update())
        if refund_row:
            if refund_row.payment_id != payment.id or refund_row.amount_paise != amount_paise:
                raise ValueError("Refund mismatch")
            refund_row.razorpay_refund_id = rzp_refund_id
            if refund_row.status == "PROCESSED" or (refund_row.status == "FAILED" and target_status == "PENDING"):
                return
        if refund_row is None:
            refund_row = BillingRefund(
                company_id=payment.company_id,
                payment_id=payment.id,
                invoice_id=invoice.id if invoice else None,
                gateway_mode=payment.gateway_mode,
                razorpay_refund_id=rzp_refund_id,
                idempotency_key=f"wh_{rzp_refund_id}",
                amount_paise=amount_paise,
                currency=str(ref_entity.get("currency") or payment.currency).upper(),
                speed=str(ref_entity.get("speed_processed") or ref_entity.get("speed_requested") or "normal"),
                reason=str((ref_entity.get("notes") or {}).get("reason") or "Razorpay webhook refund"),
                status=target_status,
                processed_at=datetime.now(timezone.utc) if target_status == RefundStatus.PROCESSED.value else None,
                provider_payload_json=ref_entity,
            )
            session.add(refund_row)
            await session.flush()
        else:
            # Never regress from PROCESSED back to PENDING
            if refund_row.status != RefundStatus.PROCESSED.value:
                refund_row.status = target_status
                if target_status == RefundStatus.PROCESSED.value:
                    refund_row.processed_at = datetime.now(timezone.utc)
                elif target_status == RefundStatus.FAILED.value:
                    refund_row.failure_reason = ref_entity.get("failure_reason") or "Refund failed at gateway."
                refund_row.provider_payload_json = ref_entity

        if refund_row.status == RefundStatus.PROCESSED.value:
            await apply_processed_refund_effects(session, payment=payment, refund=refund_row, invoice=invoice)
        return

    if event_type.startswith("subscription."):
        rzp_sub_id = str(sub_entity.get("id") or event.razorpay_subscription_id or "")
        if not rzp_sub_id:
            return
        sub = (
            await session.execute(
                select(BillingSubscription).where(BillingSubscription.razorpay_subscription_id == rzp_sub_id).with_for_update()
            )
        ).scalar_one_or_none()

        if event_type == "subscription.charged" and pay_entity:
            payment = await _ensure_recurring_payment_from_webhook(session, event, pay_entity, subscription=sub)
            if payment is not None and pay_entity.get("status") == "captured" and pay_entity.get("captured") is True:
                await finalize_captured_payment(
                    session,
                    payment=payment,
                    provider_payment=pay_entity,
                    source="subscription_webhook",
                    event_time=created_at_ts,
                )
            return

        if sub is None:
            return
        event.company_id = sub.company_id
        status_map = {
            "subscription.authenticated": BillingSubscriptionStatus.PENDING.value,
            "subscription.activated": BillingSubscriptionStatus.ACTIVE.value,
            "subscription.pending": BillingSubscriptionStatus.PAST_DUE.value,
            "subscription.halted": BillingSubscriptionStatus.HALTED.value,
            "subscription.paused": BillingSubscriptionStatus.PAUSED.value,
            "subscription.resumed": BillingSubscriptionStatus.ACTIVE.value,
            "subscription.cancelled": BillingSubscriptionStatus.CANCELLED.value,
            "subscription.completed": BillingSubscriptionStatus.EXPIRED.value,
        }
        new_status = status_map.get(event_type)
        if new_status and sub.status not in {"EXPIRED", "CANCELLED"}:
            remote = await razorpay_service.fetch_subscription_async(rzp_sub_id)
            if remote.get("status") != sub_entity.get("status") or remote.get("id") != rzp_sub_id:
                return
            if new_status == "ACTIVE" and not sub.current_period_end:
                return
            await _transition_subscription(
                session,
                sub,
                to_status=new_status,
                event_type=event_type,
                source="webhook",
                payload=sub_entity,
                force=True,
            )
            await sync_company_entitlements(session, sub.company_id, gateway_mode=sub.gateway_mode)
        return

    if event_type.startswith("payment.dispute."):
        disp_id = str(disp_entity.get("id") or "")
        disp_pay_id = str(disp_entity.get("payment_id") or "")
        if not disp_id or not disp_pay_id:
            return
        payment = await _find_payment_for_event(session, event)
        if payment is None:
            return
        event.company_id = payment.company_id
        disp = (
            await session.execute(select(BillingDispute).where(BillingDispute.razorpay_dispute_id == disp_id))
        ).scalar_one_or_none()
        if disp is None:
            disp = BillingDispute(
                company_id=payment.company_id,
                payment_id=payment.id,
                gateway_mode=payment.gateway_mode,
                razorpay_dispute_id=disp_id,
                razorpay_payment_id=disp_pay_id,
                amount_paise=int(disp_entity.get("amount") or payment.amount_paise),
                currency=str(disp_entity.get("currency") or payment.currency).upper(),
                reason_code=disp_entity.get("reason_code"),
                phase=disp_entity.get("phase"),
                status=str(disp_entity.get("status") or "open").lower(),
                provider_payload_json=disp_entity,
            )
            session.add(disp)
        else:
            disp.status = str(disp_entity.get("status") or disp.status).lower()
            disp.phase = disp_entity.get("phase") or disp.phase
            disp.provider_payload_json = disp_entity
            if event_type in {"payment.dispute.won", "payment.dispute.lost", "payment.dispute.closed"}:
                disp.resolved_at = datetime.now(timezone.utc)
        await record_billing_audit(
            session,
            company_id=payment.company_id,
            action=f"DISPUTE_{event_type.split('.')[-1].upper()}",
            resource_type="billing_dispute",
            resource_id=disp_id,
            after_state={"status": disp.status, "amount_paise": disp.amount_paise},
            gateway_mode=payment.gateway_mode,
        )


async def _ensure_recurring_payment_from_webhook(
    session: AsyncSession,
    event: BillingWebhookEvent,
    pay_entity: Dict[str, Any],
    *,
    subscription: Optional[BillingSubscription] = None,
) -> Optional[BillingPayment]:
    rzp_sub_id = event.razorpay_subscription_id
    if subscription is None and rzp_sub_id:
        subscription = (
            await session.execute(
                select(BillingSubscription).where(BillingSubscription.razorpay_subscription_id == rzp_sub_id)
            )
        ).scalar_one_or_none()

    company_id: Optional[uuid.UUID] = subscription.company_id if subscription else None
    chk_id: Optional[uuid.UUID] = None
    mode = subscription.gateway_mode if subscription else event.gateway_mode
    if rzp_sub_id:
        chk = (
            await session.execute(
                select(BillingCheckoutSession).where(BillingCheckoutSession.razorpay_subscription_id == rzp_sub_id)
            )
        ).scalar_one_or_none()
        if chk:
            if company_id and company_id != chk.company_id:
                raise ValueError("Mandate tenant mismatch")
            company_id = chk.company_id
            chk_id = chk.id
            mode = chk.gateway_mode

    if company_id is None:
        return None
    rzp_pay_id = str(pay_entity.get("id") or "")
    if rzp_pay_id:
        existing = (
            await session.execute(select(BillingPayment).where(BillingPayment.razorpay_payment_id == rzp_pay_id))
        ).scalar_one_or_none()
        if existing is not None:
            return existing

    if not chk_id or pay_entity.get("subscription_id") != rzp_sub_id:
        raise ValueError("Missing mandate evidence")
    amt = chk.total_amount_paise
    if amt <= 0:
        return None
    payment = BillingPayment(
        company_id=company_id,
        subscription_id=subscription.id if subscription else None,
        checkout_session_id=chk_id,
        gateway_mode=mode,
        razorpay_order_id=pay_entity.get("order_id"),
        razorpay_payment_id=rzp_pay_id or None,
        razorpay_subscription_id=rzp_sub_id,
        status=BillingPaymentStatus.CREATED.value,
        amount_paise=amt,
        currency=chk.currency,
        provider_payload_json=pay_entity,
    )
    session.add(payment)
    await session.flush()
    return payment
