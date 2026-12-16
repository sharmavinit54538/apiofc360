"""Platform Super Admin Billing, Revenue Analytics, Refunds, Webhooks & Reconciliation APIs."""

from __future__ import annotations

import csv
from datetime import timedelta, datetime, time, timezone
from io import StringIO
import logging
from typing import Any, Dict, List, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException
from app.core.rbac import require_super_admin
from app.db.base import tenant_id_ctx
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.billing import (
    BillingAuditLog,
    BillingCheckoutSession,
    BillingInvoice,
    BillingPayment,
    BillingPaymentStatus,
    BillingPlan,
    BillingReconciliationRun,
    BillingRefund,
    BillingSubscription,
    BillingSubscriptionStatus,
    BillingWebhookEvent,
    RefundStatus,
    WebhookEventStatus,
)
from app.models.company import Company
from app.schemas.auth import APIResponse
from app.schemas.billing_schemas import (
    SuperAdminPolicyUpdateRequest,
    SuperAdminReconcileRequest,
    SuperAdminRefundRequest,
)
from app.services.billing_reconciliation_service import run_payment_reconciliation
from app.services.billing_service import (
    initiate_super_admin_refund,
    record_billing_audit,
)
from app.services.billing_webhook_service import process_webhook_event
from app.services.entitlement_service import get_platform_policy
from app.services.gst_invoice_service import format_inr
from app.services.razorpay_service import razorpay_service

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/billing",
    tags=["Super Admin Billing & Finance"],
    dependencies=[Depends(require_super_admin)],
)


def _resolve_mode(mode: Optional[str]) -> str:
    if mode and mode.strip().lower() in {"test", "live"}:
        return mode.strip().lower()
    return razorpay_service.detected_mode if razorpay_service.detected_mode in {"test", "live"} else "test"


def _parse_date_bounds(
    start_date: Optional[str],
    end_date: Optional[str],
) -> tuple[Optional[datetime], Optional[datetime]]:
    start_dt: Optional[datetime] = None
    end_dt: Optional[datetime] = None
    if start_date:
        try:
            d = datetime.strptime(start_date.strip(), "%Y-%m-%d").date()
            start_dt = datetime.combine(d, time.min, tzinfo=timezone.utc)
        except ValueError as exc:
            raise AppException(message="start_date must be YYYY-MM-DD.", status_code=400, code="INVALID_DATE") from exc
    if end_date:
        try:
            d = datetime.strptime(end_date.strip(), "%Y-%m-%d").date()
            end_dt = datetime.combine(d, time.max, tzinfo=timezone.utc)
        except ValueError as exc:
            raise AppException(message="end_date must be YYYY-MM-DD.", status_code=400, code="INVALID_DATE") from exc
    return start_dt, end_dt


def _csv_safe(value: Any) -> str:
    s = "" if value is None else str(value)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{s}"
    return s


def _admin_uid(claims: Dict[str, Any]) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(str(claims.get("sub"))) if claims.get("sub") else None
    except ValueError:
        return None


@router.get("/overview", response_model=APIResponse[Dict[str, Any]])
async def get_super_admin_billing_overview(
    mode: Optional[str] = Query(default=None, description="Gateway mode filter: test or live"),
    start_date: Optional[str] = Query(default=None, description="YYYY-MM-DD"),
    end_date: Optional[str] = Query(default=None, description="YYYY-MM-DD"),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Compute verified platform revenue, MRR/ARR, conversion, churn, webhook, and reconciliation KPIs."""
    tenant_id_ctx.set(None)
    active_mode = _resolve_mode(mode)
    start_dt, end_dt = _parse_date_bounds(start_date, end_date)

    # Subscription KPIs (point-in-time for mode)
    subs = (
        await session.execute(
            select(BillingSubscription).where(BillingSubscription.gateway_mode == active_mode)
        )
    ).scalars().all()
    plans = {
        p.id: p
        for p in (await session.execute(select(BillingPlan))).scalars().all()
    }

    active_subs = [s for s in subs if s.status == BillingSubscriptionStatus.ACTIVE.value]
    trial_subs = [s for s in subs if s.status == BillingSubscriptionStatus.TRIALING.value]
    expired_subs = [s for s in subs if s.status == BillingSubscriptionStatus.EXPIRED.value]
    cancelled_subs = [s for s in subs if s.status == BillingSubscriptionStatus.CANCELLED.value]
    at_risk_subs = [
        s for s in subs if s.status in {BillingSubscriptionStatus.PAST_DUE.value, BillingSubscriptionStatus.GRACE_PERIOD.value, BillingSubscriptionStatus.HALTED.value}
    ]

    recurring = [s for s in active_subs if s.billing_mode == "razorpay_recurring" and s.razorpay_subscription_id]
    mrr_paise = sum(int(s.mrr_paise or 0) for s in recurring)
    arr_paise = sum(int(s.arr_paise or 0) for s in recurring)
    paid_orgs = len({s.company_id for s in active_subs})

    # Payment aggregates with optional date range
    pay_filters = [BillingPayment.gateway_mode == active_mode]
    inv_filters = [BillingInvoice.gateway_mode == active_mode, BillingInvoice.status.in_(["paid", "partially_refunded", "refunded"])]
    ref_filters = [BillingRefund.gateway_mode == active_mode, BillingRefund.status == RefundStatus.PROCESSED.value]
    if start_dt:
        pay_filters.append(func.coalesce(BillingPayment.captured_at, BillingPayment.created_at) >= start_dt)
        inv_filters.append(BillingInvoice.issued_at >= start_dt)
        ref_filters.append(func.coalesce(BillingRefund.processed_at, BillingRefund.created_at) >= start_dt)
    if end_dt:
        pay_filters.append(func.coalesce(BillingPayment.captured_at, BillingPayment.created_at) <= end_dt)
        inv_filters.append(BillingInvoice.issued_at <= end_dt)
        ref_filters.append(func.coalesce(BillingRefund.processed_at, BillingRefund.created_at) <= end_dt)

    payments = (await session.execute(select(BillingPayment).where(*pay_filters))).scalars().all()
    captured_statuses = {
        BillingPaymentStatus.CAPTURED.value,
        BillingPaymentStatus.PARTIALLY_REFUNDED.value,
        BillingPaymentStatus.REFUNDED.value,
    }
    captured_payments = [p for p in payments if p.status in captured_statuses]
    failed_payments = [p for p in payments if p.status == BillingPaymentStatus.FAILED.value]
    pending_payments = [p for p in payments if p.status in {BillingPaymentStatus.CREATED.value, BillingPaymentStatus.AUTHORIZED.value}]

    gross_captured_paise = sum(int(p.amount_paise or 0) for p in captured_payments)
    refunds = (await session.execute(select(BillingRefund).where(*ref_filters))).scalars().all()
    refunded_paise = sum(int(r.amount_paise or 0) for r in refunds)
    net_collected_paise = gross_captured_paise - refunded_paise

    invs = (await session.execute(select(BillingInvoice).where(*inv_filters))).scalars().all()
    tax_collected_paise = sum(int(i.tax_paise or 0) for i in invs)

    gateway_fees_paise = sum(int(p.fee_paise or 0) for p in captured_payments)
    after_fees = gross_captured_paise - gateway_fees_paise if all(p.fee_paise is not None for p in captured_payments) else None

    # Renewal rate, churn, trial-to-paid
    ever_trialed = [s for s in subs if s.trial_starts_at is not None]
    converted_trials = [s for s in ever_trialed if s.status == BillingSubscriptionStatus.ACTIVE.value or s.unit_amount_paise > 0]
    trial_to_paid = round((len(converted_trials) / len(ever_trialed)) * 100, 2) if ever_trialed else 0.0

    terminal_count = len(cancelled_subs) + len(expired_subs)
    denom = len(active_subs) + terminal_count
    churn_rate = round((terminal_count / denom) * 100, 2) if denom > 0 else 0.0
    renewal_rate = round(100.0 - churn_rate, 2) if denom > 0 else 0.0

    # Revenue by plan
    plan_revenue: Dict[str, Dict[str, Any]] = {}
    for p in plans.values():
        plan_revenue[p.code] = {
            "plan_code": p.code,
            "plan_name": p.name,
            "active_subscriptions": 0,
            "mrr_paise": 0,
            "captured_revenue_paise": 0,
        }
    for s in active_subs:
        pl = plans.get(s.plan_id)
        if pl and pl.code in plan_revenue:
            plan_revenue[pl.code]["active_subscriptions"] += 1
            if s in recurring:
                plan_revenue[pl.code]["mrr_paise"] += int(s.mrr_paise or 0)
    checkout_plans = dict((await session.execute(
        select(BillingCheckoutSession.id, BillingCheckoutSession.plan_id).where(
            BillingCheckoutSession.id.in_([p.checkout_session_id for p in captured_payments]))
    )).all())
    for pay in captured_payments:
        pl = plans.get(checkout_plans.get(pay.checkout_session_id))
        if pl and pl.code in plan_revenue:
            plan_revenue[pl.code]["captured_revenue_paise"] += int(pay.amount_paise or 0)

    # Webhook health
    wh_rows = (
        await session.execute(
            select(BillingWebhookEvent.status, func.count(BillingWebhookEvent.id))
            .where(BillingWebhookEvent.gateway_mode == active_mode)
            .group_by(BillingWebhookEvent.status)
        )
    ).all()
    webhook_health = {row[0]: int(row[1]) for row in wh_rows}

    latest_recon = (
        await session.execute(
            select(BillingReconciliationRun)
            .where(BillingReconciliationRun.gateway_mode == active_mode)
            .order_by(desc(BillingReconciliationRun.started_at))
        )
    ).scalars().first()

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Super Admin billing overview retrieved.",
        data={
            "gateway_mode": active_mode,
            "currency": "INR",
            "kpis": {
                "mrr_paise": mrr_paise,
                "arr_paise": arr_paise,
                "gross_captured_paise": gross_captured_paise,
                "tax_collected_paise": tax_collected_paise,
                "refunded_paise": refunded_paise,
                "net_collected_paise": net_collected_paise,
                "gateway_fees_paise": gateway_fees_paise,
                "settled_funds_paise": None,
                "estimated_after_fees_paise": after_fees,
                "invoiced_paise": sum(i.total_paise for i in invs),
                "expiring_subscriptions": sum(1 for sub in active_subs if sub.current_period_end
                    and datetime.now(timezone.utc) < sub.current_period_end <= datetime.now(timezone.utc) + timedelta(days=7)),
                "active_subscriptions": len(active_subs),
                "free_trials": len(trial_subs),
                "paid_organizations": paid_orgs,
                "expired_subscriptions": len(expired_subs),
                "cancelled_subscriptions": len(cancelled_subs),
                "at_risk_subscriptions": len(at_risk_subs),
                "captured_payments_count": len(captured_payments),
                "failed_payments_count": len(failed_payments),
                "failed_payments_paise": sum(int(p.amount_paise or 0) for p in failed_payments),
                "pending_payments_count": len(pending_payments),
                "pending_payments_paise": sum(int(p.amount_paise or 0) for p in pending_payments),
                "refunds_count": len(refunds),
                "renewal_rate_percent": renewal_rate,
                "churn_rate_percent": churn_rate,
                "trial_to_paid_conversion_percent": trial_to_paid,
            },
            "revenue_by_plan": list(plan_revenue.values()),
            "webhook_health": webhook_health,
            "reconciliation": (
                {
                    "id": str(latest_recon.id),
                    "status": latest_recon.status,
                    "trigger_source": latest_recon.trigger_source,
                    "discrepancies_found": latest_recon.discrepancies_found,
                    "auto_recovered_count": latest_recon.auto_recovered_count,
                    "discrepancies": latest_recon.discrepancies_json or [],
                    "completed_at": latest_recon.completed_at.isoformat() if latest_recon.completed_at else None,
                }
                if latest_recon
                else None
            ),
        },
    )


@router.get("/transactions", response_model=APIResponse[Dict[str, Any]])
async def list_platform_transactions(
    mode: Optional[str] = Query(default=None),
    payment_status: Optional[str] = Query(default=None, alias="status"),
    q: Optional[str] = Query(default=None),
    start_date: Optional[str] = Query(default=None),
    end_date: Optional[str] = Query(default=None),
    limit: int = Query(default=25, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """List paginated transactions across all organizations with search and date filters."""
    tenant_id_ctx.set(None)
    active_mode = _resolve_mode(mode)
    start_dt, end_dt = _parse_date_bounds(start_date, end_date)

    filters: List[Any] = [BillingPayment.gateway_mode == active_mode]
    if payment_status:
        filters.append(BillingPayment.status == payment_status.strip().upper())
    if start_dt:
        filters.append(BillingPayment.created_at >= start_dt)
    if end_dt:
        filters.append(BillingPayment.created_at <= end_dt)
    if q and q.strip():
        pat = f"%{q.strip()}%"
        filters.append(
            or_(
                Company.name.ilike(pat),
                BillingPayment.razorpay_payment_id.ilike(pat),
                BillingPayment.razorpay_order_id.ilike(pat),
            )
        )

    base_stmt = select(BillingPayment, Company.name.label("company_name")).join(
        Company, BillingPayment.company_id == Company.id
    ).where(*filters)

    total = (
        await session.execute(select(func.count()).select_from(base_stmt.subquery()))
    ).scalar() or 0
    rows = (
        await session.execute(base_stmt.order_by(desc(BillingPayment.created_at)).offset(offset).limit(limit))
    ).all()

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Platform transactions retrieved.",
        data={
            "items": [
                {
                    "id": str(pay.id),
                    "company_id": str(pay.company_id),
                    "company_name": co_name,
                    "gateway_mode": pay.gateway_mode,
                    "razorpay_order_id": pay.razorpay_order_id,
                    "razorpay_payment_id": pay.razorpay_payment_id,
                    "razorpay_subscription_id": pay.razorpay_subscription_id,
                    "status": pay.status,
                    "amount_paise": pay.amount_paise,
                    "refunded_paise": pay.refunded_paise,
                    "fee_paise": pay.fee_paise,
                    "net_settlement_paise": pay.net_settlement_paise,
                    "amount_formatted": format_inr(pay.amount_paise),
                    "currency": pay.currency,
                    "method": pay.method,
                    "verified_via": pay.verified_via,
                    "failure_reason": pay.failure_reason,
                    "captured_at": pay.captured_at.isoformat() if pay.captured_at else None,
                    "created_at": pay.created_at.isoformat() if pay.created_at else None,
                }
                for pay, co_name in rows
            ],
            "total": int(total),
            "limit": limit,
            "offset": offset,
        },
    )


@router.get("/subscriptions", response_model=APIResponse[Dict[str, Any]])
async def list_platform_subscriptions(
    mode: Optional[str] = Query(default=None),
    sub_status: Optional[str] = Query(default=None, alias="status"),
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=25, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """List platform-wide organization subscriptions."""
    tenant_id_ctx.set(None)
    active_mode = _resolve_mode(mode)
    filters: List[Any] = [BillingSubscription.gateway_mode == active_mode]
    if sub_status:
        filters.append(BillingSubscription.status == sub_status.strip().upper())
    if q and q.strip():
        pat = f"%{q.strip()}%"
        filters.append(
            or_(
                Company.name.ilike(pat),
                BillingPlan.name.ilike(pat),
                BillingSubscription.razorpay_subscription_id.ilike(pat),
            )
        )

    stmt = (
        select(BillingSubscription, Company.name.label("company_name"), BillingPlan.name.label("plan_name"), BillingPlan.code.label("plan_code"))
        .join(Company, BillingSubscription.company_id == Company.id)
        .join(BillingPlan, BillingSubscription.plan_id == BillingPlan.id)
        .where(*filters)
    )
    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
    rows = (await session.execute(stmt.order_by(desc(BillingSubscription.created_at)).offset(offset).limit(limit))).all()

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Platform subscriptions retrieved.",
        data={
            "items": [
                {
                    "id": str(sub.id),
                    "company_id": str(sub.company_id),
                    "company_name": co_name,
                    "plan_code": pl_code,
                    "plan_name": pl_name,
                    "status": sub.status,
                    "billing_mode": sub.billing_mode,
                    "billing_cycle": sub.billing_cycle,
                    "seat_limit": sub.seat_limit,
                    "unit_amount_paise": sub.unit_amount_paise,
                    "mrr_paise": sub.mrr_paise,
                    "arr_paise": sub.arr_paise,
                    "trial_ends_at": sub.trial_ends_at.isoformat() if sub.trial_ends_at else None,
                    "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
                    "next_billing_at": sub.next_billing_at.isoformat() if sub.next_billing_at else None,
                    "cancel_at_period_end": bool(sub.cancel_at_period_end),
                }
                for sub, co_name, pl_name, pl_code in rows
            ],
            "total": int(total),
            "limit": limit,
            "offset": offset,
        },
    )


@router.get("/refunds", response_model=APIResponse[Dict[str, Any]])
async def list_platform_refunds(
    mode: Optional[str] = Query(default=None),
    refund_status: Optional[str] = Query(default=None, alias="status"),
    limit: int = Query(default=25, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """List platform refunds with payment and organization context."""
    tenant_id_ctx.set(None)
    active_mode = _resolve_mode(mode)
    filters: List[Any] = [BillingRefund.gateway_mode == active_mode]
    if refund_status:
        filters.append(BillingRefund.status == refund_status.strip().upper())

    stmt = (
        select(BillingRefund, Company.name.label("company_name"), BillingPayment.razorpay_payment_id.label("rzp_payment_id"))
        .join(Company, BillingRefund.company_id == Company.id)
        .join(BillingPayment, BillingRefund.payment_id == BillingPayment.id)
        .where(*filters)
    )
    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
    rows = (await session.execute(stmt.order_by(desc(BillingRefund.created_at)).offset(offset).limit(limit))).all()

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Refund ledger retrieved.",
        data={
            "items": [
                {
                    "id": str(rf.id),
                    "company_id": str(rf.company_id),
                    "company_name": co_name,
                    "payment_id": str(rf.payment_id),
                    "razorpay_payment_id": rzp_pay_id,
                    "razorpay_refund_id": rf.razorpay_refund_id,
                    "amount_paise": rf.amount_paise,
                    "amount_formatted": format_inr(rf.amount_paise),
                    "currency": rf.currency,
                    "speed": rf.speed,
                    "status": rf.status,
                    "reason": rf.reason,
                    "apply_entitlement_action": rf.apply_entitlement_action,
                    "processed_at": rf.processed_at.isoformat() if rf.processed_at else None,
                    "created_at": rf.created_at.isoformat() if rf.created_at else None,
                }
                for rf, co_name, rzp_pay_id in rows
            ],
            "total": int(total),
            "limit": limit,
            "offset": offset,
        },
    )


@router.post("/refunds", response_model=APIResponse[Dict[str, Any]])
async def trigger_super_admin_refund(
    payload: SuperAdminRefundRequest,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Initiate a verified full or partial refund through Razorpay with idempotency."""
    tenant_id_ctx.set(None)
    grants = claims.get("permissions")
    if not isinstance(grants, list) or "billing:refund" not in grants:
        raise AppException(message="Explicit refund permission required.", status_code=403, code="REFUND_FORBIDDEN")
    refund_row = await initiate_super_admin_refund(
        session,
        payment_id=payload.payment_id,
        amount_paise=payload.amount_paise,
        reason=payload.reason,
        speed=payload.speed,
        entitlement_action=payload.apply_entitlement_action,
        idempotency_key=payload.idempotency_key,
        admin_user_id=_admin_uid(claims),
        admin_email=str(claims.get("email") or ""),
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Refund initiated.",
        data={
            "id": str(refund_row.id),
            "payment_id": str(refund_row.payment_id),
            "razorpay_refund_id": refund_row.razorpay_refund_id,
            "amount_paise": refund_row.amount_paise,
            "status": refund_row.status,
            "reason": refund_row.reason,
            "processed_at": refund_row.processed_at.isoformat() if refund_row.processed_at else None,
        },
    )


@router.get("/webhooks", response_model=APIResponse[Dict[str, Any]])
async def list_platform_webhooks(
    mode: Optional[str] = Query(default=None),
    wh_status: Optional[str] = Query(default=None, alias="status"),
    event_type: Optional[str] = Query(default=None),
    limit: int = Query(default=30, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Inspect verified webhook ingestion, failures, dead-letters, and retry state."""
    tenant_id_ctx.set(None)
    active_mode = _resolve_mode(mode)
    filters: List[Any] = [BillingWebhookEvent.gateway_mode == active_mode]
    if wh_status:
        filters.append(BillingWebhookEvent.status == wh_status.strip().upper())
    if event_type:
        filters.append(BillingWebhookEvent.event_type == event_type.strip())

    total = (await session.execute(select(func.count(BillingWebhookEvent.id)).where(*filters))).scalar() or 0
    rows = (
        await session.execute(
            select(BillingWebhookEvent)
            .where(*filters)
            .order_by(desc(BillingWebhookEvent.created_at))
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Webhook events retrieved.",
        data={
            "items": [
                {
                    "id": str(ev.id),
                    "event_id": ev.event_id,
                    "event_type": ev.event_type,
                    "status": ev.status,
                    "attempt_count": ev.attempt_count,
                    "max_attempts": ev.max_attempts,
                    "razorpay_order_id": ev.razorpay_order_id,
                    "razorpay_payment_id": ev.razorpay_payment_id,
                    "razorpay_subscription_id": ev.razorpay_subscription_id,
                    "razorpay_refund_id": ev.razorpay_refund_id,
                    "last_error": ev.last_error,
                    "next_retry_at": ev.next_retry_at.isoformat() if ev.next_retry_at else None,
                    "processed_at": ev.processed_at.isoformat() if ev.processed_at else None,
                    "created_at": ev.created_at.isoformat() if ev.created_at else None,
                }
                for ev in rows
            ],
            "total": int(total),
            "limit": limit,
            "offset": offset,
        },
    )


@router.post("/webhooks/{webhook_id}/replay", response_model=APIResponse[Dict[str, Any]])
async def replay_platform_webhook(
    webhook_id: uuid.UUID,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Controlled replay of a verified webhook event (including DEAD_LETTER events)."""
    tenant_id_ctx.set(None)
    ev = await session.get(BillingWebhookEvent, webhook_id)
    if ev is None:
        raise AppException(message="Webhook event not found.", status_code=404, code="WEBHOOK_NOT_FOUND")
    if ev.status == WebhookEventStatus.DEAD_LETTER.value:
        ev.status = WebhookEventStatus.RETRY_SCHEDULED.value
        ev.max_attempts = max(int(ev.max_attempts), int(ev.attempt_count) + 1)
        await session.flush()

    processed_ev = await process_webhook_event(session, webhook_id)
    await record_billing_audit(
        session,
        company_id=processed_ev.company_id,
        action="WEBHOOK_REPLAYED",
        resource_type="billing_webhook_event",
        resource_id=str(webhook_id),
        actor_user_id=_admin_uid(claims),
        actor_role="super_admin",
        actor_email=str(claims.get("email") or ""),
        after_state={"status": processed_ev.status, "attempt_count": processed_ev.attempt_count},
        gateway_mode=processed_ev.gateway_mode,
    )
    await session.commit()
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Webhook event replayed.",
        data={"id": str(processed_ev.id), "status": processed_ev.status, "last_error": processed_ev.last_error},
    )


@router.post("/reconcile", response_model=APIResponse[Dict[str, Any]])
async def trigger_platform_reconciliation(
    payload: SuperAdminReconcileRequest = SuperAdminReconcileRequest(),
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Manually trigger payment, order, refund, and subscription reconciliation against Razorpay."""
    tenant_id_ctx.set(None)
    run = await run_payment_reconciliation(
        session,
        trigger_source="manual",
        triggered_by=_admin_uid(claims),
        lookback_hours=payload.lookback_hours,
    )
    await record_billing_audit(
        session,
        company_id=None,
        action="BILLING_RECONCILIATION_RUN",
        resource_type="billing_reconciliation_run",
        resource_id=str(run.id),
        actor_user_id=_admin_uid(claims),
        actor_role="super_admin",
        actor_email=str(claims.get("email") or ""),
        after_state=run.summary_json,
        gateway_mode=run.gateway_mode,
    )
    await session.commit()
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Reconciliation completed.",
        data={
            "id": str(run.id),
            "status": run.status,
            "summary": run.summary_json,
            "discrepancies": run.discrepancies_json,
            "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        },
    )


@router.get("/reconcile/runs", response_model=APIResponse[Dict[str, Any]])
async def list_reconciliation_runs(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """List historical payment reconciliation runs."""
    tenant_id_ctx.set(None)
    total = (await session.execute(select(func.count(BillingReconciliationRun.id)))).scalar() or 0
    runs = (
        await session.execute(
            select(BillingReconciliationRun)
            .order_by(desc(BillingReconciliationRun.started_at))
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Reconciliation history retrieved.",
        data={
            "items": [
                {
                    "id": str(r.id),
                    "gateway_mode": r.gateway_mode,
                    "trigger_source": r.trigger_source,
                    "status": r.status,
                    "orders_checked": r.orders_checked,
                    "payments_checked": r.payments_checked,
                    "refunds_checked": r.refunds_checked,
                    "subscriptions_checked": r.subscriptions_checked,
                    "auto_recovered_count": r.auto_recovered_count,
                    "discrepancies_found": r.discrepancies_found,
                    "discrepancies": r.discrepancies_json or [],
                    "started_at": r.started_at.isoformat() if r.started_at else None,
                    "completed_at": r.completed_at.isoformat() if r.completed_at else None,
                }
                for r in runs
            ],
            "total": int(total),
            "limit": limit,
            "offset": offset,
        },
    )


@router.get("/audit-logs", response_model=APIResponse[Dict[str, Any]])
async def list_billing_audit_logs(
    action: Optional[str] = Query(default=None),
    limit: int = Query(default=30, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """List immutable financial audit logs for all billing changes."""
    tenant_id_ctx.set(None)
    filters = []
    if action:
        filters.append(BillingAuditLog.action == action.strip())
    total = (await session.execute(select(func.count(BillingAuditLog.id)).where(*filters))).scalar() or 0
    rows = (
        await session.execute(
            select(BillingAuditLog)
            .where(*filters)
            .order_by(desc(BillingAuditLog.created_at))
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Financial audit logs retrieved.",
        data={
            "items": [
                {
                    "id": str(a.id),
                    "company_id": str(a.company_id) if a.company_id else None,
                    "actor_user_id": str(a.actor_user_id) if a.actor_user_id else None,
                    "actor_role": a.actor_role,
                    "actor_email": a.actor_email,
                    "action": a.action,
                    "resource_type": a.resource_type,
                    "resource_id": a.resource_id,
                    "gateway_mode": a.gateway_mode,
                    "before_state": a.before_state_json,
                    "after_state": a.after_state_json,
                    "created_at": a.created_at.isoformat() if a.created_at else None,
                }
                for a in rows
            ],
            "total": int(total),
            "limit": limit,
            "offset": offset,
        },
    )


@router.get("/policy", response_model=APIResponse[Dict[str, Any]])
async def get_billing_platform_policy(
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Read configurable platform trial, grace period, downgrade, and supplier GST policies."""
    tenant_id_ctx.set(None)
    pol = await get_platform_policy(session)
    await session.commit()
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Platform billing policy retrieved.",
        data={
            "trial_days": pol.trial_days,
            "grace_period_days": pol.grace_period_days,
            "checkout_session_ttl_minutes": pol.checkout_session_ttl_minutes,
            "allow_self_serve_downgrade": pol.allow_self_serve_downgrade,
            "downgrade_timing": pol.downgrade_timing,
            "upgrade_proration_enabled": pol.upgrade_proration_enabled,
            "recurring_subscriptions_enabled": pol.recurring_subscriptions_enabled,
            "free_plan_enabled": pol.free_plan_enabled,
            "expired_access_mode": pol.expired_access_mode,
            "supplier_legal_name": pol.supplier_legal_name,
            "supplier_gstin": pol.supplier_gstin,
            "supplier_state_code": pol.supplier_state_code,
            "supplier_state_name": pol.supplier_state_name,
            "supplier_address": pol.supplier_address,
            "supplier_email": pol.supplier_email,
            "default_sac_code": pol.default_sac_code,
            "gst_enabled": pol.gst_enabled,
            "invoice_terms": pol.invoice_terms,
            "refund_policy_notes": pol.refund_policy_notes,
        },
    )


@router.patch("/policy", response_model=APIResponse[Dict[str, Any]])
async def update_billing_platform_policy(
    payload: SuperAdminPolicyUpdateRequest,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Update configurable platform billing and GST supplier settings."""
    tenant_id_ctx.set(None)
    pol = await get_platform_policy(session)
    updates = payload.model_dump(exclude_unset=True)
    before = {"trial_days": pol.trial_days, "grace_period_days": pol.grace_period_days, "gst_enabled": pol.gst_enabled}
    for k, v in updates.items():
        if hasattr(pol, k):
            setattr(pol, k, v)
    await record_billing_audit(
        session,
        company_id=None,
        action="PLATFORM_BILLING_POLICY_UPDATED",
        resource_type="billing_platform_policy",
        resource_id=str(pol.id),
        actor_user_id=_admin_uid(claims),
        actor_role="super_admin",
        actor_email=str(claims.get("email") or ""),
        before_state=before,
        after_state=updates,
    )
    await session.commit()
    return await get_billing_platform_policy(session=session)


@router.get("/export/transactions.csv")
async def export_transactions_csv(
    mode: Optional[str] = Query(default=None),
    start_date: Optional[str] = Query(default=None),
    end_date: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
):
    """Export platform billing ledger CSV with spreadsheet formula-injection protection."""
    tenant_id_ctx.set(None)
    active_mode = _resolve_mode(mode)
    start_dt, end_dt = _parse_date_bounds(start_date, end_date)
    filters: List[Any] = [BillingPayment.gateway_mode == active_mode]
    if start_dt:
        filters.append(BillingPayment.created_at >= start_dt)
    if end_dt:
        filters.append(BillingPayment.created_at <= end_dt)

    rows = (
        await session.execute(
            select(BillingPayment, Company.name)
            .join(Company, BillingPayment.company_id == Company.id)
            .where(*filters)
            .order_by(desc(BillingPayment.created_at))
            .limit(5000)
        )
    ).all()

    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Payment UUID",
            "Organization",
            "Mode",
            "Order ID",
            "Razorpay Payment ID",
            "Status",
            "Amount (INR)",
            "Refunded (INR)",
            "Currency",
            "Method",
            "Captured At (UTC)",
        ]
    )
    for pay, co_name in rows:
        writer.writerow(
            [
                str(pay.id),
                _csv_safe(co_name),
                pay.gateway_mode,
                _csv_safe(pay.razorpay_order_id or ""),
                _csv_safe(pay.razorpay_payment_id or ""),
                pay.status,
                f"{pay.amount_paise / 100:.2f}",
                f"{(pay.refunded_paise or 0) / 100:.2f}",
                pay.currency,
                _csv_safe(pay.method or ""),
                pay.captured_at.isoformat() if pay.captured_at else "",
            ]
        )

    csv_bytes = buf.getvalue().encode("utf-8")
    return StreamingResponse(
        iter([csv_bytes]),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="ofc360-transactions-{active_mode}.csv"',
            "X-Content-Type-Options": "nosniff",
        },
    )
