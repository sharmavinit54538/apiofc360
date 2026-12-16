"""Scheduled and on-demand payment reconciliation & subscription lifecycle service."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.billing import (
    BillingInvoice,
    BillingOrder,
    BillingPayment,
    BillingPaymentStatus,
    BillingPlan,
    BillingReconciliationRun,
    BillingRefund,
    BillingSubscription,
    BillingSubscriptionEvent,
    BillingSubscriptionStatus,
    BillingWebhookEvent,
    RefundStatus,
    WebhookEventStatus,
)
from app.services.billing_notification_service import send_billing_email
from app.services.billing_service import (
    _active_mode,
    _transition_subscription,
    apply_processed_refund_effects,
    finalize_captured_payment,
    record_billing_audit,
)
from app.services.billing_webhook_service import process_webhook_event
from app.services.entitlement_service import get_platform_policy, sync_company_entitlements
from app.services.gst_invoice_service import format_inr
from app.services.razorpay_service import razorpay_service

logger = logging.getLogger(__name__)


async def run_payment_reconciliation(
    session: AsyncSession,
    *,
    trigger_source: str = "scheduled",
    triggered_by: Optional[uuid.UUID] = None,
    lookback_hours: int = 48,
) -> BillingReconciliationRun:
    """Reconcile local Orders, Payments, Refunds, and Subscriptions against Razorpay API."""
    mode = _active_mode()
    now = datetime.now(timezone.utc)
    window_start = now - timedelta(hours=max(1, lookback_hours))

    run = BillingReconciliationRun(
        gateway_mode=mode,
        trigger_source=trigger_source,
        triggered_by=triggered_by,
        status="RUNNING",
        window_start=window_start,
        window_end=now,
        started_at=now,
    )
    session.add(run)
    await session.flush()

    discrepancies: List[Dict[str, Any]] = []
    auto_recovered = 0
    orders_checked = 0
    payments_checked = 0
    refunds_checked = 0
    subscriptions_checked = 0

    try:
        # 1. Reconcile unresolved local orders / payments (CREATED, PENDING, AUTHORIZED)
        unresolved_payments = (
            await session.execute(
                select(BillingPayment).where(
                    BillingPayment.gateway_mode == mode,
                    BillingPayment.status.in_(
                        [
                            BillingPaymentStatus.CREATED.value,
                            BillingPaymentStatus.AUTHORIZED.value,
                        ]
                    ),
                    BillingPayment.created_at >= window_start,
                )
            )
        ).scalars().all()

        for pay in unresolved_payments:
            payments_checked += 1
            if pay.razorpay_order_id:
                orders_checked += 1
                try:
                    order_payments = await razorpay_service.fetch_order_payments_async(pay.razorpay_order_id)
                except Exception as exc:
                    discrepancies.append(
                        {"type": "order_fetch_failed", "payment_id": str(pay.id), "order_id": pay.razorpay_order_id, "error": type(exc).__name__}
                    )
                    continue

                captured = next((p for p in order_payments if p.get("status") == "captured" and p.get("captured") is True), None)
                if captured is not None:
                    if int(captured.get("amount") or 0) != pay.amount_paise or str(captured.get("currency") or "").upper() != pay.currency.upper():
                        discrepancies.append(
                            {
                                "type": "amount_or_currency_mismatch",
                                "payment_id": str(pay.id),
                                "razorpay_payment_id": captured.get("id"),
                                "local_amount_paise": pay.amount_paise,
                                "provider_amount_paise": captured.get("amount"),
                            }
                        )
                        continue
                    changed, _, _, _ = await finalize_captured_payment(
                        session,
                        payment=pay,
                        provider_payment=captured,
                        source="reconciliation",
                    )
                    if changed:
                        auto_recovered += 1
                else:
                    auth_pay = next((p for p in order_payments if p.get("status") == "authorized"), None)
                    if auth_pay is not None and pay.status == BillingPaymentStatus.CREATED.value:
                        pay.status = BillingPaymentStatus.AUTHORIZED.value
                        pay.razorpay_payment_id = auth_pay.get("id")
                        pay.authorized_at = now
                        discrepancies.append(
                            {
                                "type": "authorized_uncaptured_payment",
                                "payment_id": str(pay.id),
                                "razorpay_payment_id": auth_pay.get("id"),
                            }
                        )

        # 2. Check provider captured payments in window missing locally or out-of-sync
        try:
            provider_payments = await razorpay_service.list_payments_async(
                from_ts=int(window_start.timestamp()),
                to_ts=int(now.timestamp()),
                count=100,
            )
            for rp in provider_payments:
                payments_checked += 1
                rp_id = str(rp.get("id") or "")
                rp_order_id = rp.get("order_id")
                if not rp_id:
                    continue
                local_pay = (
                    await session.execute(
                        select(BillingPayment).where(
                            BillingPayment.gateway_mode == mode,
                            (BillingPayment.razorpay_payment_id == rp_id)
                            | (BillingPayment.razorpay_order_id == rp_order_id if rp_order_id else False)
                        )
                    )
                ).scalars().first()
                if local_pay is None:
                    if rp.get("status") == "captured":
                        discrepancies.append(
                            {
                                "type": "captured_payment_missing_locally",
                                "razorpay_payment_id": rp_id,
                                "razorpay_order_id": rp_order_id,
                                "amount_paise": rp.get("amount"),
                            }
                        )
                    continue

                if rp.get("status") == "captured" and rp.get("captured") is True:
                    if local_pay.status not in {
                        BillingPaymentStatus.CAPTURED.value,
                        BillingPaymentStatus.PARTIALLY_REFUNDED.value,
                        BillingPaymentStatus.REFUNDED.value,
                    }:
                        if int(rp.get("amount") or 0) == local_pay.amount_paise:
                            changed, _, _, _ = await finalize_captured_payment(
                                session,
                                payment=local_pay,
                                provider_payment=rp,
                                source="reconciliation",
                            )
                            if changed:
                                auto_recovered += 1
                        else:
                            discrepancies.append(
                                {
                                    "type": "amount_mismatch",
                                    "payment_id": str(local_pay.id),
                                    "razorpay_payment_id": rp_id,
                                    "local_amount_paise": local_pay.amount_paise,
                                    "provider_amount_paise": rp.get("amount"),
                                }
                            )
                    elif local_pay.fee_paise is None and rp.get("fee") is not None:
                        local_pay.fee_paise = int(rp.get("fee") or 0)
                        local_pay.tax_on_fee_paise = int(rp.get("tax") or 0)
                        local_pay.net_settlement_paise = max(0, local_pay.amount_paise - local_pay.fee_paise)
        except Exception as exc:
            discrepancies.append({"type": "provider_payments_list_error", "error": type(exc).__name__})

        # 3. Reconcile pending local refunds
        pending_refunds = (
            await session.execute(
                select(BillingRefund).where(
                    BillingRefund.gateway_mode == mode,
                    BillingRefund.status == RefundStatus.PENDING.value,
                )
            )
        ).scalars().all()
        for rf in pending_refunds:
            refunds_checked += 1
            if not rf.razorpay_refund_id:
                continue
            try:
                rp_rf = await razorpay_service.fetch_refund_async(rf.razorpay_refund_id)
                st = str(rp_rf.get("status") or "").lower()
                if st == "processed":
                    rf.status = RefundStatus.PROCESSED.value
                    rf.processed_at = now
                    rf.provider_payload_json = rp_rf
                    pay = await session.get(BillingPayment, rf.payment_id)
                    inv = await session.get(BillingInvoice, rf.invoice_id) if rf.invoice_id else None
                    if pay:
                        await apply_processed_refund_effects(session, payment=pay, refund=rf, invoice=inv)
                    auto_recovered += 1
                elif st == "failed":
                    rf.status = RefundStatus.FAILED.value
                    rf.failure_reason = "Refund marked failed by Razorpay."
                    rf.provider_payload_json = rp_rf
            except Exception as exc:
                discrepancies.append({"type": "refund_fetch_failed", "refund_id": str(rf.id), "error": type(exc).__name__})

        # 4. Check for captured payments missing active subscription or duplicate invoices
        dup_inv = (
            await session.execute(
                select(BillingInvoice.payment_id, func.count(BillingInvoice.id))
                .where(BillingInvoice.payment_id.is_not(None))
                .group_by(BillingInvoice.payment_id)
                .having(func.count(BillingInvoice.id) > 1)
            )
        ).fetchall()
        for pid, cnt in dup_inv:
            discrepancies.append({"type": "duplicate_invoice", "payment_id": str(pid), "count": int(cnt)})

        subs = (
            await session.execute(
                select(BillingSubscription).where(
                    BillingSubscription.gateway_mode == mode,
                    BillingSubscription.razorpay_subscription_id.is_not(None),
                    BillingSubscription.status.notin_([BillingSubscriptionStatus.CANCELLED.value, BillingSubscriptionStatus.EXPIRED.value]),
                )
            )
        ).scalars().all()
        for sub in subs:
            subscriptions_checked += 1
            try:
                rp_sub = await razorpay_service.fetch_subscription_async(sub.razorpay_subscription_id or "")
                rp_st = str(rp_sub.get("status") or "").lower()
                if rp_st == "halted" and sub.status != BillingSubscriptionStatus.HALTED.value:
                    await _transition_subscription(session, sub, to_status=BillingSubscriptionStatus.HALTED.value, event_type="reconcile.halted", source="reconciliation", force=True)
                    await sync_company_entitlements(session, sub.company_id, gateway_mode=mode)
                    auto_recovered += 1
            except Exception as exc:
                discrepancies.append({"type": "subscription_sync_error", "subscription_id": str(sub.id), "error": type(exc).__name__})

        run.orders_checked = orders_checked
        run.payments_checked = payments_checked
        run.subscriptions_checked = subscriptions_checked
        run.refunds_checked = refunds_checked
        run.auto_recovered_count = auto_recovered
        run.discrepancies_found = len(discrepancies)
        run.discrepancies_json = discrepancies
        run.status = "COMPLETED_WITH_DISCREPANCIES" if discrepancies else "COMPLETED"
        run.completed_at = datetime.now(timezone.utc)
        run.summary_json = {
            "gateway_mode": mode,
            "auto_recovered_count": auto_recovered,
            "discrepancies_found": len(discrepancies),
        }
        await record_billing_audit(
            session,
            company_id=None,
            action="RECONCILIATION_COMPLETED",
            resource_type="billing_reconciliation_run",
            resource_id=str(run.id),
            actor_user_id=triggered_by,
            after_state=run.summary_json,
            gateway_mode=mode,
        )
        await session.commit()
        return run
    except Exception as exc:
        run.status = "FAILED"
        run.completed_at = datetime.now(timezone.utc)
        run.summary_json = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
        await session.commit()
        raise


async def process_subscription_expirations_and_reminders(session: AsyncSession) -> Dict[str, int]:
    """Process trial expirations, grace-period expirations, scheduled downgrades, and renewal reminders."""
    now = datetime.now(timezone.utc)
    policy = await get_platform_policy(session)
    grace_days = int(policy.grace_period_days or settings.BILLING_GRACE_PERIOD_DAYS)
    counts = {"trials_expired": 0, "entered_grace": 0, "grace_expired": 0, "downgrades_applied": 0, "reminders_sent": 0}

    subs = (
        await session.execute(
            select(BillingSubscription).where(
                BillingSubscription.status.in_(
                    [
                        BillingSubscriptionStatus.TRIALING.value,
                        BillingSubscriptionStatus.ACTIVE.value,
                        BillingSubscriptionStatus.PAST_DUE.value,
                        BillingSubscriptionStatus.GRACE_PERIOD.value,
                    ]
                )
            ).with_for_update()
        )
    ).scalars().all()

    for sub in subs:
        plan = await session.get(BillingPlan, sub.plan_id)
        if sub.status == BillingSubscriptionStatus.TRIALING.value and sub.trial_ends_at:
            trial_end = sub.trial_ends_at if sub.trial_ends_at.tzinfo else sub.trial_ends_at.replace(tzinfo=timezone.utc)
            if trial_end <= now:
                await _transition_subscription(session, sub, to_status=BillingSubscriptionStatus.EXPIRED.value, event_type="trial.expired", source="celery_beat")
                sub.expired_at = now
                await sync_company_entitlements(session, sub.company_id, gateway_mode=sub.gateway_mode)
                counts["trials_expired"] += 1
            elif trial_end <= now + timedelta(days=3):
                await send_billing_email(
                    session,
                    company_id=sub.company_id,
                    event_type="trial_expiring",
                    dedupe_key=f"trial_expiring:{sub.id}",
                    context={"plan_name": plan.name if plan else "OFC360", "trial_ends_at": trial_end.strftime("%Y-%m-%d"), "seat_limit": sub.seat_limit},
                    gateway_mode=sub.gateway_mode,
                )
                counts["reminders_sent"] += 1

        elif sub.status == BillingSubscriptionStatus.ACTIVE.value and sub.current_period_end:
            p_end = sub.current_period_end if sub.current_period_end.tzinfo else sub.current_period_end.replace(tzinfo=timezone.utc)
            if p_end <= now:
                if sub.cancel_at_period_end:
                    await _transition_subscription(session, sub, to_status=BillingSubscriptionStatus.CANCELLED.value, event_type="subscription.cancelled_at_period_end", source="celery_beat")
                    sub.expired_at = now
                    await sync_company_entitlements(session, sub.company_id, gateway_mode=sub.gateway_mode)
                elif sub.pending_plan_id:
                    target_plan = await session.get(BillingPlan, sub.pending_plan_id)
                    if target_plan:
                        sub.plan_id = target_plan.id
                        sub.billing_cycle = sub.pending_billing_cycle or sub.billing_cycle
                        sub.seat_limit = sub.pending_seat_limit or sub.seat_limit
                        sub.pending_plan_id = None
                        sub.pending_billing_cycle = None
                        sub.pending_seat_limit = None
                        session.add(
                            BillingSubscriptionEvent(
                                subscription_id=sub.id,
                                company_id=sub.company_id,
                                event_type="subscription.downgrade_applied",
                                from_status=sub.status,
                                to_status=BillingSubscriptionStatus.PAST_DUE.value,
                                source="celery_beat",
                            )
                        )
                        counts["downgrades_applied"] += 1
                    sub.grace_period_ends_at = p_end + timedelta(days=grace_days)
                    await _transition_subscription(session, sub, to_status=BillingSubscriptionStatus.GRACE_PERIOD.value, event_type="subscription.grace_started", source="celery_beat")
                    await sync_company_entitlements(session, sub.company_id, gateway_mode=sub.gateway_mode)
                    counts["entered_grace"] += 1
                else:
                    sub.grace_period_ends_at = p_end + timedelta(days=grace_days)
                    await _transition_subscription(session, sub, to_status=BillingSubscriptionStatus.GRACE_PERIOD.value, event_type="subscription.grace_started", source="celery_beat")
                    await sync_company_entitlements(session, sub.company_id, gateway_mode=sub.gateway_mode)
                    counts["entered_grace"] += 1
            elif p_end <= now + timedelta(days=5) and not sub.cancel_at_period_end:
                await send_billing_email(
                    session,
                    company_id=sub.company_id,
                    event_type="upcoming_renewal",
                    dedupe_key=f"upcoming_renewal:{sub.id}:{p_end.strftime('%Y%m%d')}",
                    context={
                        "plan_name": plan.name if plan else "OFC360",
                        "billing_cycle": sub.billing_cycle.capitalize(),
                        "next_billing_date": p_end.strftime("%Y-%m-%d"),
                    },
                    gateway_mode=sub.gateway_mode,
                )
                counts["reminders_sent"] += 1

        elif sub.status in {BillingSubscriptionStatus.GRACE_PERIOD.value, BillingSubscriptionStatus.PAST_DUE.value}:
            g_end = sub.grace_period_ends_at or sub.current_period_end
            if g_end:
                g_utc = g_end if g_end.tzinfo else g_end.replace(tzinfo=timezone.utc)
                if g_utc <= now:
                    await _transition_subscription(session, sub, to_status=BillingSubscriptionStatus.EXPIRED.value, event_type="subscription.grace_expired", source="celery_beat")
                    sub.expired_at = now
                    await sync_company_entitlements(session, sub.company_id, gateway_mode=sub.gateway_mode)
                    counts["grace_expired"] += 1

    await session.commit()
    return counts


async def retry_due_webhook_events(session: AsyncSession) -> int:
    """Retry webhook events scheduled for exponential backoff."""
    now = datetime.now(timezone.utc)
    due = (
        await session.execute(
            select(BillingWebhookEvent.id)
            .where(
                (BillingWebhookEvent.status == "RECEIVED") |
                ((BillingWebhookEvent.status == "RETRY_SCHEDULED") & (BillingWebhookEvent.next_retry_at <= now)),
            )
            .limit(50)
        )
    ).scalars().all()
    processed = 0
    for eid in due:
        await process_webhook_event(session, eid)
        processed += 1
    return processed
