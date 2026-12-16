"""Canonical OFC360 SaaS Billing, Checkout, Subscription, GST Invoice & Webhook API routes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Dict, List, Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppException
from app.core.rate_limiter import rate_limit_check
from app.core.rbac import normalize_operational_role
from app.db.base import tenant_id_ctx
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims, get_current_user_claims_optional
from app.models.billing import (
    BillingCheckoutSession,
    BillingCreditNote,
    BillingInvoice,
    BillingInvoiceItem,
    BillingPayment,
    BillingPaymentAttempt,
    BillingPaymentStatus,
    BillingPlan,
    BillingRefund,
    BillingSubscription,
    CheckoutSessionStatus,
)
from app.models.company import Company
from app.schemas.auth import APIResponse
from app.schemas.billing_schemas import (
    BillingProfileUpdateRequest,
    CancelSubscriptionRequest,
    ChangePlanRequest,
    CheckoutOrderRequest,
    CheckoutQuoteRequest,
    CouponValidateRequest,
    CreateRecurringSubscriptionRequest,
    StartTrialRequest,
    TenantRefundRequest,
    VerifyOrderPaymentRequest,
    VerifySubscriptionPaymentRequest,
)
from app.services.billing_service import (
    calculate_authoritative_quote,
    cancel_pending_checkout,
    cancel_subscription,
    change_subscription_plan,
    create_checkout_order,
    find_pending_checkout,
    recover_open_order,
    create_recurring_subscription,
    ensure_billing_plans_synced,
    get_or_create_billing_customer,
    list_organization_refunds,
    record_billing_audit,
    request_organization_refund,
    resolve_billing_plan,
    resume_subscription,
    serialize_billing_plan,
    serialize_quote,
    start_free_trial,
    validate_coupon_for_company,
    verify_checkout_payment,
    verify_recurring_subscription_payment,
)
from app.services.billing_webhook_service import ingest_razorpay_webhook
from app.services.entitlement_service import (
    evaluate_effective_subscription_status,
    get_entitlement_snapshot,
    get_platform_policy,
)
from app.services.gst_invoice_service import (
    derive_state_code,
    format_inr,
    generate_invoice_pdf_bytes,
    normalize_country_code,
    normalize_gstin,
)
from app.services.razorpay_service import razorpay_service
from app.workers.billing_tasks import dispatch_billing_webhook_processing

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing", tags=["Billing & Subscriptions"])

RESTRICTED_BILLING_ROLES = frozenset({"manager", "employee", "it_admin", "recruiter", "intern"})

BILLING_VIEW_ROLES = frozenset(
    {
        "super_admin",
        "hr_admin",
        "executive",
    }
)
BILLING_MANAGE_ROLES = frozenset({"hr_admin"})


def _extract_permissions(claims: Dict[str, Any]) -> set[str]:
    raw = claims.get("permissions")
    if isinstance(raw, (list, tuple, set)):
        return {str(p).strip().lower() for p in raw if p}
    return set()


def _normalized_billing_role(claims: Dict[str, Any]) -> str:
    norm = normalize_operational_role(claims)
    if norm:
        return norm
    return str(claims.get("role") or "").strip().lower().replace("-", "_").replace(" ", "_")


def _request_ip_ua(request: Request) -> tuple[Optional[str], Optional[str]]:
    ip = request.client.host if request.client else None
    ua = (request.headers.get("user-agent") or "").strip()[:255] or None
    return ip, ua


def require_billing_viewer(claims: Dict[str, Any]) -> None:
    """Enforce read access for HR Admin, Executive, Finance, and Super Admin; deny Manager/Employee/IT Admin."""
    role = _normalized_billing_role(claims)
    if role in RESTRICTED_BILLING_ROLES:
        raise AppException(
            message="Access denied. Manager, Employee, and IT Admin roles do not have access to organization billing.",
            status_code=status.HTTP_403_FORBIDDEN,
            code="BILLING_VIEW_FORBIDDEN",
        )
    perms = _extract_permissions(claims)
    if role in BILLING_VIEW_ROLES or "billing:view" in perms or "billing:manage" in perms:
        return
    raise AppException(
        message="Access denied. Organization billing view permission required.",
        status_code=status.HTTP_403_FORBIDDEN,
        code="BILLING_VIEW_FORBIDDEN",
    )


def require_billing_manager(claims: Dict[str, Any]) -> None:
    """Grant organization payment & billing management strictly to HR Admin only."""
    role = _normalized_billing_role(claims)
    if role == "hr_admin":
        return
    raise AppException(
        message="Access denied. Only HR Admin can initiate payments or manage billing.",
        status_code=status.HTTP_403_FORBIDDEN,
        code="BILLING_MANAGE_FORBIDDEN",
    )


# Preserve backwards-compatible symbol name imported elsewhere, now strictly hardened.
check_admin_or_manager = require_billing_manager


def _resolve_company_id(claims: Dict[str, Any]) -> uuid.UUID:
    raw = claims.get("company_id")
    if not raw:
        raise AppException(
            message="User is not associated with an organization.",
            status_code=status.HTTP_403_FORBIDDEN,
            code="NO_ORGANIZATION",
        )
    try:
        return uuid.UUID(str(raw))
    except ValueError as exc:
        raise AppException(
            message="Invalid organization context.",
            status_code=status.HTTP_400_BAD_REQUEST,
            code="INVALID_ORGANIZATION",
        ) from exc


def _resolve_user_id(claims: Dict[str, Any]) -> Optional[uuid.UUID]:
    raw = claims.get("sub")
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        return None


def _active_mode() -> str:
    return razorpay_service.detected_mode if razorpay_service.detected_mode in {"test", "live"} else "test"


async def _rate_limit_billing(
    request: Request,
    company_id: uuid.UUID,
    scope: str,
    limit: int = 20,
    window_seconds: int = 60,
) -> None:
    await rate_limit_check(
        f"billing_{scope}:{company_id}",
        request,
        limit=limit,
        window_seconds=window_seconds,
        fail_open=True,
    )


def _serialize_invoice(
    inv: BillingInvoice,
    items: Optional[List[BillingInvoiceItem]] = None,
    credit_notes: Optional[List[BillingCreditNote]] = None,
) -> Dict[str, Any]:
    return {
        "id": str(inv.id),
        "invoice_number": inv.invoice_number,
        "razorpay_invoice_id": inv.razorpay_invoice_id,
        "document_source": inv.document_source,
        "status": inv.status,
        "currency": inv.currency,
        "subtotal_paise": inv.subtotal_paise,
        "discount_paise": inv.discount_paise,
        "taxable_paise": inv.taxable_paise,
        "cgst_paise": inv.cgst_paise,
        "sgst_paise": inv.sgst_paise,
        "igst_paise": inv.igst_paise,
        "tax_paise": inv.tax_paise,
        "total_paise": inv.total_paise,
        "amount_paid_paise": inv.amount_paid_paise,
        "total_formatted": format_inr(inv.total_paise),
        "sac_code": inv.sac_code,
        "tax_treatment": inv.tax_treatment,
        "supplier_snapshot": inv.supplier_snapshot_json or {},
        "customer_snapshot": inv.customer_snapshot_json or {},
        "period_start": inv.period_start.isoformat() if inv.period_start else None,
        "period_end": inv.period_end.isoformat() if inv.period_end else None,
        "issued_at": inv.issued_at.isoformat() if inv.issued_at else None,
        "paid_at": inv.paid_at.isoformat() if inv.paid_at else None,
        "download_url": f"/api/v1/billing/invoices/{inv.id}/download",
        "items": [
            {
                "id": str(it.id),
                "description": it.description,
                "sac_code": it.sac_code,
                "quantity": it.quantity,
                "unit_amount_paise": it.unit_amount_paise,
                "discount_paise": it.discount_paise,
                "taxable_paise": it.taxable_paise,
                "cgst_rate_percent": float(it.cgst_rate_percent),
                "sgst_rate_percent": float(it.sgst_rate_percent),
                "igst_rate_percent": float(it.igst_rate_percent),
                "tax_paise": it.tax_paise,
                "total_paise": it.total_paise,
            }
            for it in (items if items is not None else (inv.items or []))
        ],
        "credit_notes": [
            {
                "id": str(cn.id),
                "credit_note_number": cn.credit_note_number,
                "total_paise": cn.total_paise,
                "taxable_paise": cn.taxable_paise,
                "tax_paise": cn.tax_paise,
                "reason": cn.reason,
                "issued_at": cn.issued_at.isoformat() if cn.issued_at else None,
            }
            for cn in (credit_notes or [])
        ],
    }


def _serialize_payment(
    pay: BillingPayment,
    invoice: Optional[BillingInvoice] = None,
) -> Dict[str, Any]:
    return {
        "id": str(pay.id),
        "order_id": pay.razorpay_order_id,
        "razorpay_order_id": pay.razorpay_order_id,
        "razorpay_payment_id": pay.razorpay_payment_id,
        "razorpay_subscription_id": pay.razorpay_subscription_id,
        "gateway_mode": pay.gateway_mode,
        "status": pay.status,
        "amount_paise": pay.amount_paise,
        "refunded_paise": pay.refunded_paise,
        "amount_formatted": format_inr(pay.amount_paise),
        "currency": pay.currency,
        "method": pay.method,
        "method_details": pay.method_details_json or {},
        "failure_code": pay.failure_code,
        "failure_reason": pay.failure_reason,
        "verified_via": pay.verified_via,
        "authorized_at": pay.authorized_at.isoformat() if pay.authorized_at else None,
        "captured_at": pay.captured_at.isoformat() if pay.captured_at else None,
        "created_at": pay.created_at.isoformat() if pay.created_at else None,
        "invoice_id": str(invoice.id) if invoice else None,
        "invoice_number": invoice.invoice_number if invoice else None,
    }


def _serialize_customer(cust: Any) -> Dict[str, Any]:
    return {
        "id": str(cust.id),
        "company_id": str(cust.company_id),
        "gateway_mode": cust.gateway_mode,
        "razorpay_customer_id": cust.razorpay_customer_id,
        "legal_name": cust.legal_name,
        "billing_email": cust.billing_email,
        "billing_contact_name": cust.billing_contact_name,
        "billing_phone": cust.billing_phone,
        "address_line1": cust.address_line1,
        "address_line2": cust.address_line2,
        "city": cust.city,
        "state": cust.state,
        "state_code": cust.state_code,
        "postal_code": cust.postal_code,
        "country": cust.country,
        "gstin": cust.gstin,
        "place_of_supply_state_code": cust.place_of_supply_state_code,
        "tax_exempt": bool(cust.tax_exempt),
    }


# ---------------------------------------------------------------------------
# Plans & Quote
# ---------------------------------------------------------------------------


@router.get("/plans", response_model=APIResponse[Dict[str, Any]])
async def list_billing_plans(
    session: AsyncSession = Depends(get_db_session),
    claims: Optional[Dict[str, Any]] = Depends(get_current_user_claims_optional),
) -> APIResponse[Dict[str, Any]]:
    """Return active DB-backed OFC360 subscription plans and safe publishable gateway metadata."""
    plans = await ensure_billing_plans_synced(session)
    policy = await get_platform_policy(session)
    await session.commit()

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Subscription plans retrieved.",
        data={
            "plans": [serialize_billing_plan(p) for p in plans if p.is_active],
            "billing_enabled": bool(settings.BILLING_ENABLED),
            "gateway_mode": _active_mode(),
            "razorpay_key_id": razorpay_service.key_id or None,
            "key_id": razorpay_service.key_id or None,
            "recurring_subscriptions_enabled": bool(
                policy.recurring_subscriptions_enabled or settings.BILLING_RAZORPAY_SUBSCRIPTIONS_ENABLED
            ),
            "trial_days": int(policy.trial_days or settings.BILLING_DEFAULT_TRIAL_DAYS),
            "currency": settings.RAZORPAY_CURRENCY or "INR",
        },
    )


@router.get("/plans/{plan_id}", response_model=APIResponse[Dict[str, Any]])
async def get_billing_plan(
    plan_id: str,
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Return a single plan by UUID, legacy ID, or code."""
    plan = await resolve_billing_plan(session, plan_id=plan_id, plan_code=plan_id)
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Subscription plan retrieved.",
        data=serialize_billing_plan(plan),
    )


@router.post("/checkout/quote", response_model=APIResponse[Dict[str, Any]])
async def preview_checkout_quote(
    payload: CheckoutQuoteRequest,
    request: Request,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Calculate authoritative server-side pricing, coupon discount, and Indian GST breakdown."""
    require_billing_manager(claims)
    company_id = _resolve_company_id(claims)
    await _rate_limit_billing(request, company_id, "quote", limit=40, window_seconds=60)

    company = (await session.execute(select(Company).where(Company.id == company_id))).scalar_one_or_none()
    if company is None:
        raise AppException(message="Organization not found.", status_code=status.HTTP_404_NOT_FOUND, code="COMPANY_NOT_FOUND")

    quote = await calculate_authoritative_quote(
        session,
        company=company,
        plan_id=payload.plan_id,
        plan_code=payload.plan_code,
        billing_cycle=payload.billing_cycle,
        employee_count=payload.employee_count,
        coupon_code=payload.coupon_code,
        apply_proration=payload.apply_proration,
    )
    await session.commit()
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Checkout quote calculated.",
        data=serialize_quote(quote),
    )


# ---------------------------------------------------------------------------
# Checkout Order & Verification
# ---------------------------------------------------------------------------


@router.post("/checkout/order", response_model=APIResponse[Dict[str, Any]])
async def create_billing_checkout_order(
    payload: CheckoutOrderRequest,
    request: Request,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
) -> APIResponse[Dict[str, Any]]:
    """Create a tenant-isolated checkout session and Razorpay Order with authoritative server pricing."""
    require_billing_manager(claims)
    company_id = _resolve_company_id(claims)
    await _rate_limit_billing(request, company_id, "checkout_order", limit=15, window_seconds=60)

    if payload.organization_id and payload.organization_id != str(company_id):
        raise AppException(
            message="Cannot initiate checkout for another organization.",
            status_code=status.HTTP_403_FORBIDDEN,
            code="CROSS_TENANT_ACCESS_DENIED",
        )

    ip_address, user_agent = _request_ip_ua(request)
    result = await create_checkout_order(
        session,
        company_id=company_id,
        user_id=_resolve_user_id(claims),
        actor_role=_normalized_billing_role(claims),
        actor_email=str(claims.get("email") or ""),
        plan_id=payload.plan_id,
        plan_code=payload.plan_code,
        billing_cycle=payload.billing_cycle,
        employee_count=payload.employee_count,
        coupon_code=payload.coupon_code,
        expected_amount_paise=payload.expected_amount_paise,
        checkout_reference=payload.checkout_reference,
        idempotency_key=idempotency_key,
        apply_proration=payload.apply_proration,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Checkout order created.",
        data=result,
    )


@router.get("/checkout/pending", response_model=APIResponse[Dict[str, Any]])
async def pending_checkout(
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    require_billing_manager(claims)
    chk = await find_pending_checkout(session, _resolve_company_id(claims), _active_mode())
    return APIResponse(success=True, message="Checkout lookup complete.", data={
        "checkout": None if not chk else {
            "session_id": str(chk.id), "status": chk.status, "pricing": chk.pricing_snapshot_json,
            "checkout_reference": chk.checkout_reference, "expires_at": chk.expires_at.isoformat(),
        }
    })


@router.get("/checkout/{session_id}/status", response_model=APIResponse[Dict[str, Any]])
async def get_checkout_session_status(
    session_id: uuid.UUID,
    request: Request,
    sync: bool = Query(default=False, description="When true, query Razorpay order payments for recovery."),
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Retrieve checkout session status; optionally recover uncertain payments after browser refresh."""
    if sync:
        require_billing_manager(claims)
    else:
        require_billing_viewer(claims)
    company_id = _resolve_company_id(claims)

    chk = (
        await session.execute(
            select(BillingCheckoutSession).where(
                BillingCheckoutSession.id == session_id,
                BillingCheckoutSession.gateway_mode == _active_mode(),
                BillingCheckoutSession.company_id == company_id,
            )
        )
    ).scalar_one_or_none()
    if chk is None:
        raise AppException(
            message="Checkout session not found.",
            status_code=status.HTTP_404_NOT_FOUND,
            code="CHECKOUT_SESSION_NOT_FOUND",
        )

    if sync:
        require_billing_manager(claims)
        if chk.status == CheckoutSessionStatus.OPEN.value:
            recovered = await recover_open_order(session, chk)
            if not recovered:
                now = datetime.now(timezone.utc)
                if chk.expires_at <= now:
                    chk.status = CheckoutSessionStatus.EXPIRED.value
                    chk.failure_reason = chk.failure_reason or "Checkout session expired before gateway order creation."
                    await session.commit()
                elif chk.created_at and (now - chk.created_at) >= timedelta(seconds=15):
                    chk.status = CheckoutSessionStatus.FAILED.value
                    chk.failure_reason = chk.failure_reason or "Previous checkout did not complete at Razorpay. Please try again."
                    await session.commit()

    payment = (
        await session.execute(
            select(BillingPayment)
            .where(BillingPayment.checkout_session_id == chk.id, BillingPayment.company_id == company_id)
            .order_by(desc(BillingPayment.created_at))
        )
    ).scalars().first()

    # Optional recovery from Razorpay order payments after refresh / interrupted callback
    if (
        sync
        and payment is not None
        and payment.status in {"CREATED", "AUTHORIZED", "FAILED"}
        and chk.razorpay_order_id
    ):
        from app.services.billing_service import finalize_captured_payment
        payment = await session.get(BillingPayment, payment.id, with_for_update=True, populate_existing=True)
        order_payments = await razorpay_service.fetch_order_payments_async(chk.razorpay_order_id)
        if payment.status in {"CREATED", "AUTHORIZED", "FAILED"}:
            captured = [p for p in order_payments if p.get("status") == "captured" and p.get("captured") is True]
            if len(captured) > 1:
                raise AppException(message="Multiple captures require review.", status_code=409, code="AMBIGUOUS_CAPTURE")
            if captured:
                ip_address, user_agent = _request_ip_ua(request)
                await finalize_captured_payment(
                    session,
                    payment=payment,
                    provider_payment=captured[0],
                    source="checkout_status_recovery",
                    actor_user_id=_resolve_user_id(claims),
                    actor_role=_normalized_billing_role(claims),
                    actor_email=str(claims.get("email") or ""),
                    ip_address=ip_address,
                    user_agent=user_agent,
                )
            elif any(p.get("status") == "authorized" for p in order_payments):
                payment.status = "AUTHORIZED"
            elif order_payments and all(p.get("status") == "failed" for p in order_payments):
                payment.status = "FAILED"
                chk.status = "FAILED"
            elif not order_payments and payment.status == "CREATED" and chk.expires_at <= datetime.now(timezone.utc):
                chk.status = "EXPIRED"
                payment.status = BillingPaymentStatus.FAILED.value
            await session.commit()

    sub = None
    inv = None
    if payment and payment.subscription_id:
        sub = await session.get(BillingSubscription, payment.subscription_id)
    if payment:
        inv = (
            await session.execute(select(BillingInvoice).where(BillingInvoice.payment_id == payment.id))
        ).scalar_one_or_none()

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Checkout session status retrieved.",
        data={
            "session_id": str(chk.id),
            "pricing": chk.pricing_snapshot_json,
            "status": chk.status,
            "checkout_mode": chk.checkout_mode,
            "gateway_mode": chk.gateway_mode,
            "razorpay_order_id": chk.razorpay_order_id,
            "razorpay_subscription_id": chk.razorpay_subscription_id,
            "amount_paise": chk.total_amount_paise,
            "currency": chk.currency,
            "expires_at": chk.expires_at.isoformat() if chk.expires_at else None,
            "completed_at": chk.completed_at.isoformat() if chk.completed_at else None,
            "payment_id": str(payment.id) if payment else None,
            "payment_status": payment.status if payment else None,
            "razorpay_payment_id": payment.razorpay_payment_id if payment else None,
            "failure_reason": payment.failure_reason if payment else chk.failure_reason,
            "subscription_id": str(sub.id) if sub else None,
            "subscription_status": sub.status if sub else None,
            "invoice_id": str(inv.id) if inv else None,
            "invoice_number": inv.invoice_number if inv else None,
        },
    )


@router.post("/checkout/{session_id}/cancel", response_model=APIResponse[Dict[str, Any]])
async def cancel_billing_checkout_session(
    session_id: uuid.UUID,
    request: Request,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Cancel an unpaid pending checkout session after confirming no payment was captured/authorized."""
    require_billing_manager(claims)
    company_id = _resolve_company_id(claims)
    ip_address, user_agent = _request_ip_ua(request)
    chk = await cancel_pending_checkout(
        session,
        company_id=company_id,
        session_id=session_id,
        actor_user_id=_resolve_user_id(claims),
        actor_role=_normalized_billing_role(claims),
        actor_email=str(claims.get("email") or ""),
        ip_address=ip_address,
        user_agent=user_agent,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Unpaid checkout session cancelled.",
        data={"session_id": str(chk.id), "status": chk.status},
    )


@router.post("/payments/verify", response_model=APIResponse[Dict[str, Any]])
async def verify_billing_payment(
    payload: VerifyOrderPaymentRequest,
    request: Request,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Verify Razorpay Checkout payment signature + live provider capture status and activate entitlements."""
    require_billing_manager(claims)
    company_id = _resolve_company_id(claims)
    await _rate_limit_billing(request, company_id, "verify_payment", limit=30, window_seconds=60)

    ip_address, user_agent = _request_ip_ua(request)
    result = await verify_checkout_payment(
        session,
        company_id=company_id,
        razorpay_order_id=payload.razorpay_order_id,
        razorpay_payment_id=payload.razorpay_payment_id,
        razorpay_signature=payload.razorpay_signature,
        actor_user_id=_resolve_user_id(claims),
        actor_role=_normalized_billing_role(claims),
        actor_email=str(claims.get("email") or ""),
        ip_address=ip_address,
        user_agent=user_agent,
        auto_capture_authorized=payload.auto_capture,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message=result.get("message") or "Payment verification processed.",
        data=result,
    )


@router.get("/payments", response_model=APIResponse[Dict[str, Any]])
async def list_billing_payments(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    payment_status: Optional[str] = Query(default=None, alias="status"),
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """List tenant-isolated billing payments for the current organization."""
    require_billing_viewer(claims)
    company_id = _resolve_company_id(claims)
    mode = _active_mode()

    filters = [
        BillingPayment.company_id == company_id,
        BillingPayment.gateway_mode == mode,
    ]
    if payment_status:
        filters.append(BillingPayment.status == payment_status.strip().upper())

    total = (
        await session.execute(select(func.count(BillingPayment.id)).where(*filters))
    ).scalar() or 0

    rows = (
        await session.execute(
            select(BillingPayment)
            .where(*filters)
            .order_by(desc(BillingPayment.created_at))
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()

    pay_ids = [r.id for r in rows]
    inv_map: Dict[uuid.UUID, BillingInvoice] = {}
    if pay_ids:
        invs = (
            await session.execute(
                select(BillingInvoice).where(BillingInvoice.payment_id.in_(pay_ids))
            )
        ).scalars().all()
        for inv in invs:
            if inv.payment_id:
                inv_map[inv.payment_id] = inv

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Billing transactions retrieved.",
        data={
            "items": [_serialize_payment(p, inv_map.get(p.id)) for p in rows],
            "total": int(total),
            "limit": limit,
            "offset": offset,
        },
    )


@router.get("/payments/{payment_id}", response_model=APIResponse[Dict[str, Any]])
async def get_billing_payment_detail(
    payment_id: str,
    request: Request,
    sync: bool = Query(default=False, description="When true, sync unconfirmed payment with Razorpay."),
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Retrieve single payment detail with attempts and refunds for the authenticated organization."""
    if sync:
        require_billing_manager(claims)
    else:
        require_billing_viewer(claims)
    company_id = _resolve_company_id(claims)

    clean = payment_id.strip()
    predicates = [
        BillingPayment.razorpay_payment_id == clean,
        BillingPayment.razorpay_order_id == clean,
    ]
    try:
        parsed_uuid = uuid.UUID(clean)
        predicates.extend([
            BillingPayment.id == parsed_uuid,
            BillingPayment.legacy_transaction_id == parsed_uuid,
            BillingPayment.checkout_session_id == parsed_uuid,
        ])
    except ValueError:
        pass

    pay = (
        await session.execute(
            select(BillingPayment).where(BillingPayment.company_id == company_id, BillingPayment.gateway_mode == _active_mode(), or_(*predicates))
        )
    ).scalar_one_or_none()
    if pay is None:
        raise AppException(message="Payment not found.", status_code=status.HTTP_404_NOT_FOUND, code="PAYMENT_NOT_FOUND")

    if sync and pay.status in {"CREATED", "AUTHORIZED", "FAILED"} and pay.razorpay_order_id:
        from app.services.billing_service import finalize_captured_payment
        pay = await session.get(BillingPayment, pay.id, with_for_update=True, populate_existing=True)
        order_payments = await razorpay_service.fetch_order_payments_async(pay.razorpay_order_id)
        captured = [p for p in order_payments if p.get("status") == "captured" and p.get("captured") is True]
        if len(captured) > 1:
            raise AppException(message="Multiple captures require review.", status_code=409, code="AMBIGUOUS_CAPTURE")
        if captured:
            ip_address, user_agent = _request_ip_ua(request)
            await finalize_captured_payment(
                session,
                payment=pay,
                provider_payment=captured[0],
                source="payment_detail_sync",
                actor_user_id=_resolve_user_id(claims),
                actor_role=_normalized_billing_role(claims),
                actor_email=str(claims.get("email") or ""),
                ip_address=ip_address,
                user_agent=user_agent,
            )
        elif any(p.get("status") == "authorized" for p in order_payments):
            pay.status = "AUTHORIZED"
        elif order_payments and all(p.get("status") == "failed" for p in order_payments):
            pay.status = "FAILED"
        await session.commit()

    inv = (
        await session.execute(select(BillingInvoice).where(BillingInvoice.payment_id == pay.id))
    ).scalar_one_or_none()
    attempts = (
        await session.execute(
            select(BillingPaymentAttempt)
            .where(BillingPaymentAttempt.payment_id == pay.id)
            .order_by(desc(BillingPaymentAttempt.created_at))
        )
    ).scalars().all()
    refunds = (
        await session.execute(
            select(BillingRefund)
            .where(BillingRefund.payment_id == pay.id)
            .order_by(desc(BillingRefund.created_at))
        )
    ).scalars().all()

    data = _serialize_payment(pay, inv)
    data["attempts"] = [
        {
            "id": str(a.id),
            "status": a.status,
            "error_code": a.error_code,
            "error_description": a.error_description,
            "source": a.source,
            "created_at": a.created_at.isoformat() if a.created_at else None,
        }
        for a in attempts
    ]
    data["refunds"] = [
        {
            "id": str(r.id),
            "razorpay_refund_id": r.razorpay_refund_id,
            "amount_paise": r.amount_paise,
            "status": r.status,
            "reason": r.reason,
            "processed_at": r.processed_at.isoformat() if r.processed_at else None,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in refunds
    ]
    return APIResponse[Dict[str, Any]](success=True, message="Payment details retrieved.", data=data)


# ---------------------------------------------------------------------------
# Subscriptions, Trials & Lifecycle Actions
# ---------------------------------------------------------------------------


@router.get("/subscription", response_model=APIResponse[Dict[str, Any]])
async def get_organization_subscription(
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Return authoritative organization subscription, usage, entitlements, latest invoice, and outstanding items."""
    require_billing_viewer(claims)
    company_id = _resolve_company_id(claims)
    mode = _active_mode()

    company = (await session.execute(select(Company).where(Company.id == company_id))).scalar_one_or_none()
    if company is None:
        raise AppException(message="Organization not found.", status_code=status.HTTP_404_NOT_FOUND, code="COMPANY_NOT_FOUND")

    policy = await get_platform_policy(session)
    sub = (
        await session.execute(
            select(BillingSubscription)
            .where(
                BillingSubscription.company_id == company_id,
                BillingSubscription.gateway_mode == mode,
            )
            .order_by(desc(BillingSubscription.created_at))
        )
    ).scalars().first()

    ent_snap = await get_entitlement_snapshot(session, company_id)
    customer = await get_or_create_billing_customer(session, company=company, gateway_mode=mode)

    latest_invoice = (
        await session.execute(
            select(BillingInvoice)
            .where(BillingInvoice.company_id == company_id, BillingInvoice.gateway_mode == mode)
            .order_by(desc(BillingInvoice.issued_at))
        )
    ).scalars().first()

    outstanding = (
        await session.execute(
            select(BillingPayment)
            .where(
                BillingPayment.company_id == company_id,
                BillingPayment.gateway_mode == mode,
                BillingPayment.status.in_(
                    [BillingPaymentStatus.AUTHORIZED.value, BillingPaymentStatus.FAILED.value]
                ),
            )
            .order_by(desc(BillingPayment.created_at))
        )
    ).scalars().first()

    recent_payments = (
        await session.execute(
            select(BillingPayment)
            .where(BillingPayment.company_id == company_id, BillingPayment.gateway_mode == mode)
            .order_by(desc(BillingPayment.created_at))
            .limit(5)
        )
    ).scalars().all()

    sub_payload: Optional[Dict[str, Any]] = None
    if sub is not None:
        eff_status = evaluate_effective_subscription_status(
            sub, grace_days=int(policy.grace_period_days)
        )
        plan = sub.plan or await session.get(BillingPlan, sub.plan_id)
        pending_plan = await session.get(BillingPlan, sub.pending_plan_id) if sub.pending_plan_id else None
        sub_payload = {
            "id": str(sub.id),
            "status": sub.status,
            "effective_status": eff_status,
            "billing_mode": sub.billing_mode,
            "billing_cycle": sub.billing_cycle,
            "razorpay_subscription_id": sub.razorpay_subscription_id,
            "plan_id": plan.legacy_plan_id if plan else None,
            "plan_uuid": str(sub.plan_id),
            "plan_code": plan.code if plan else ent_snap["plan_code"],
            "plan_name": plan.name if plan else "OFC360",
            "seat_limit": sub.seat_limit,
            "employee_limit": sub.seat_limit,
            "total_seats": sub.seat_limit,
            "pricing_version": (sub.metadata_json or {}).get("pricing_version"),
            "included_employees": sub.included_employees,
            "extra_employees": sub.extra_employees,
            "currency": sub.currency,
            "unit_amount_paise": sub.unit_amount_paise,
            "mrr_paise": sub.mrr_paise,
            "arr_paise": sub.arr_paise,
            "trial_starts_at": sub.trial_starts_at.isoformat() if sub.trial_starts_at else None,
            "trial_ends_at": sub.trial_ends_at.isoformat() if sub.trial_ends_at else None,
            "current_period_start": sub.current_period_start.isoformat() if sub.current_period_start else None,
            "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
            "next_billing_at": sub.next_billing_at.isoformat() if sub.next_billing_at else None,
            "grace_period_ends_at": sub.grace_period_ends_at.isoformat() if sub.grace_period_ends_at else None,
            "cancel_at_period_end": bool(sub.cancel_at_period_end),
            "cancelled_at": sub.cancelled_at.isoformat() if sub.cancelled_at else None,
            "cancellation_reason": sub.cancellation_reason,
            "pending_downgrade": (
                {
                    "plan_code": pending_plan.code if pending_plan else None,
                    "plan_name": pending_plan.name if pending_plan else None,
                    "billing_cycle": sub.pending_billing_cycle,
                    "seat_limit": sub.pending_seat_limit,
                }
                if sub.pending_plan_id
                else None
            ),
        }

    await session.commit()

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Subscription summary retrieved.",
        data={
            "subscription": sub_payload,
            "trial_eligible": sub is None,
            "gateway_mode": mode,
            "recurring_subscriptions_enabled": bool(
                policy.recurring_subscriptions_enabled or settings.BILLING_RAZORPAY_SUBSCRIPTIONS_ENABLED
            ),
            "entitlements": ent_snap,
            "profile": _serialize_customer(customer),
            "latest_invoice": _serialize_invoice(latest_invoice) if latest_invoice else None,
            "outstanding_payment": _serialize_payment(outstanding) if outstanding else None,
            "recent_transactions": [_serialize_payment(p) for p in recent_payments],
        },
    )


@router.post("/trial/start", response_model=APIResponse[Dict[str, Any]])
async def activate_trial(
    payload: StartTrialRequest,
    request: Request,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Start organization's one-time free trial if eligible."""
    require_billing_manager(claims)
    company_id = _resolve_company_id(claims)
    await _rate_limit_billing(request, company_id, "start_trial", limit=5, window_seconds=60)

    ip_address, user_agent = _request_ip_ua(request)
    sub = await start_free_trial(
        session,
        company_id=company_id,
        plan_code=payload.plan_code,
        actor_user_id=_resolve_user_id(claims),
        actor_role=_normalized_billing_role(claims),
        actor_email=str(claims.get("email") or ""),
        ip_address=ip_address,
        user_agent=user_agent,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Free trial activated.",
        data={
            "subscription_id": str(sub.id),
            "status": sub.status,
            "trial_ends_at": sub.trial_ends_at.isoformat() if sub.trial_ends_at else None,
            "seat_limit": sub.seat_limit,
            "employee_limit": sub.seat_limit,
            "total_seats": sub.seat_limit,
            "pricing_version": (sub.metadata_json or {}).get("pricing_version"),
        },
    )


@router.post("/subscription/create", response_model=APIResponse[Dict[str, Any]])
async def create_recurring_billing_subscription(
    payload: CreateRecurringSubscriptionRequest,
    request: Request,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Create a Razorpay recurring subscription when recurring mode is enabled for the merchant."""
    require_billing_manager(claims)
    company_id = _resolve_company_id(claims)
    await _rate_limit_billing(request, company_id, "create_sub", limit=10, window_seconds=60)

    ip_address, user_agent = _request_ip_ua(request)
    result = await create_recurring_subscription(
        session,
        company_id=company_id,
        user_id=_resolve_user_id(claims),
        actor_role=_normalized_billing_role(claims),
        actor_email=str(claims.get("email") or ""),
        ip_address=ip_address,
        user_agent=user_agent,
        plan_id=payload.plan_id,
        plan_code=payload.plan_code,
        billing_cycle=payload.billing_cycle,
        employee_count=payload.employee_count,
        total_count=payload.total_count,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Recurring subscription created.",
        data=result,
    )


@router.post("/subscription/verify", response_model=APIResponse[Dict[str, Any]])
async def verify_recurring_billing_subscription(
    payload: VerifySubscriptionPaymentRequest,
    request: Request,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Verify Razorpay subscription checkout using documented payment_id|subscription_id signature."""
    require_billing_manager(claims)
    company_id = _resolve_company_id(claims)
    await _rate_limit_billing(request, company_id, "verify_sub", limit=20, window_seconds=60)

    ip_address, user_agent = _request_ip_ua(request)
    result = await verify_recurring_subscription_payment(
        session,
        company_id=company_id,
        razorpay_payment_id=payload.razorpay_payment_id,
        razorpay_subscription_id=payload.razorpay_subscription_id,
        razorpay_signature=payload.razorpay_signature,
        actor_user_id=_resolve_user_id(claims),
        actor_role=_normalized_billing_role(claims),
        actor_email=str(claims.get("email") or ""),
        ip_address=ip_address,
        user_agent=user_agent,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message=result.get("message") or "Subscription payment verified.",
        data=result,
    )


@router.post("/subscription/change-plan", response_model=APIResponse[Dict[str, Any]])
async def change_organization_plan(
    payload: ChangePlanRequest,
    request: Request,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Handle subscription plan upgrades (returns authoritative quote for checkout) or scheduled downgrades."""
    require_billing_manager(claims)
    company_id = _resolve_company_id(claims)
    await _rate_limit_billing(request, company_id, "change_plan", limit=15, window_seconds=60)

    ip_address, user_agent = _request_ip_ua(request)
    result = await change_subscription_plan(
        session,
        company_id=company_id,
        target_plan_code=payload.target_plan_code,
        target_billing_cycle=payload.billing_cycle,
        target_employee_count=payload.employee_count,
        actor_user_id=_resolve_user_id(claims),
        actor_role=_normalized_billing_role(claims),
        actor_email=str(claims.get("email") or ""),
        ip_address=ip_address,
        user_agent=user_agent,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Plan change evaluated.",
        data=result,
    )


@router.post("/subscription/cancel", response_model=APIResponse[Dict[str, Any]])
async def cancel_organization_subscription(
    payload: CancelSubscriptionRequest,
    request: Request,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Cancel organization subscription either immediately or at the end of the current cycle."""
    require_billing_manager(claims)
    company_id = _resolve_company_id(claims)
    await _rate_limit_billing(request, company_id, "cancel_sub", limit=10, window_seconds=60)

    ip_address, user_agent = _request_ip_ua(request)
    sub = await cancel_subscription(
        session,
        company_id=company_id,
        immediate=payload.immediate,
        reason=payload.reason,
        actor_user_id=_resolve_user_id(claims),
        actor_role=_normalized_billing_role(claims),
        actor_email=str(claims.get("email") or ""),
        ip_address=ip_address,
        user_agent=user_agent,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Subscription cancellation processed.",
        data={
            "subscription_id": str(sub.id),
            "status": sub.status,
            "cancel_at_period_end": bool(sub.cancel_at_period_end),
            "cancelled_at": sub.cancelled_at.isoformat() if sub.cancelled_at else None,
            "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
        },
    )


@router.post("/subscription/resume", response_model=APIResponse[Dict[str, Any]])
async def resume_organization_subscription(
    request: Request,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Resume a paused subscription or revert scheduled end-of-cycle cancellation."""
    require_billing_manager(claims)
    company_id = _resolve_company_id(claims)
    await _rate_limit_billing(request, company_id, "resume_sub", limit=10, window_seconds=60)

    ip_address, user_agent = _request_ip_ua(request)
    sub = await resume_subscription(
        session,
        company_id=company_id,
        actor_user_id=_resolve_user_id(claims),
        actor_role=_normalized_billing_role(claims),
        actor_email=str(claims.get("email") or ""),
        ip_address=ip_address,
        user_agent=user_agent,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Subscription resumed.",
        data={
            "subscription_id": str(sub.id),
            "status": sub.status,
            "cancel_at_period_end": bool(sub.cancel_at_period_end),
        },
    )


# ---------------------------------------------------------------------------
# GST Tax Invoices & PDF Download
# ---------------------------------------------------------------------------


@router.get("/invoices", response_model=APIResponse[Dict[str, Any]])
async def list_billing_invoices(
    invoice_status: Optional[str] = Query(default=None, alias="status"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """List tenant-isolated Indian GST invoices for the organization."""
    require_billing_viewer(claims)
    company_id = _resolve_company_id(claims)
    mode = _active_mode()

    filters = [
        BillingInvoice.company_id == company_id,
        BillingInvoice.gateway_mode == mode,
    ]
    if invoice_status:
        filters.append(BillingInvoice.status == invoice_status.strip().lower())
    total = (await session.execute(select(func.count(BillingInvoice.id)).where(*filters))).scalar() or 0
    invs = (
        await session.execute(
            select(BillingInvoice)
            .where(*filters)
            .order_by(desc(BillingInvoice.issued_at))
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()

    inv_ids = [i.id for i in invs]
    cn_map: Dict[uuid.UUID, List[BillingCreditNote]] = {}
    if inv_ids:
        cns = (
            await session.execute(select(BillingCreditNote).where(BillingCreditNote.invoice_id.in_(inv_ids)))
        ).scalars().all()
        for cn in cns:
            cn_map.setdefault(cn.invoice_id, []).append(cn)

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Invoices retrieved.",
        data={
            "items": [_serialize_invoice(inv, credit_notes=cn_map.get(inv.id, [])) for inv in invs],
            "total": int(total),
            "limit": limit,
            "offset": offset,
        },
    )


async def _load_company_invoice(
    session: AsyncSession,
    company_id: uuid.UUID,
    invoice_id_or_number: str,
) -> BillingInvoice:
    clean = invoice_id_or_number.strip()
    predicates = [BillingInvoice.invoice_number == clean]
    try:
        predicates.append(BillingInvoice.id == uuid.UUID(clean))
    except ValueError:
        pass
    inv = (
        await session.execute(
            select(BillingInvoice).where(BillingInvoice.company_id == company_id, BillingInvoice.gateway_mode == _active_mode(), or_(*predicates))
        )
    ).scalar_one_or_none()
    if inv is None:
        raise AppException(message="Invoice not found.", status_code=status.HTTP_404_NOT_FOUND, code="INVOICE_NOT_FOUND")
    return inv


@router.get("/invoices/{invoice_id}", response_model=APIResponse[Dict[str, Any]])
async def get_billing_invoice_detail(
    invoice_id: str,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Return full GST invoice details, line items, and credit notes."""
    require_billing_viewer(claims)
    company_id = _resolve_company_id(claims)
    inv = await _load_company_invoice(session, company_id, invoice_id)
    cns = (
        await session.execute(select(BillingCreditNote).where(BillingCreditNote.invoice_id == inv.id))
    ).scalars().all()
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Invoice retrieved.",
        data=_serialize_invoice(inv, credit_notes=cns),
    )


async def _stream_invoice_pdf(
    invoice_id: str,
    claims: Dict[str, Any],
    session: AsyncSession,
) -> StreamingResponse:
    require_billing_viewer(claims)
    company_id = _resolve_company_id(claims)
    inv = await _load_company_invoice(session, company_id, invoice_id)
    items = (
        await session.execute(
            select(BillingInvoiceItem)
            .where(BillingInvoiceItem.invoice_id == inv.id)
            .order_by(BillingInvoiceItem.sort_order)
        )
    ).scalars().all()
    payment = (
        await session.get(BillingPayment, inv.payment_id) if inv.payment_id else None
    )
    pdf_bytes = generate_invoice_pdf_bytes(inv, items, payment=payment)
    safe_filename = f"OFC360-{inv.invoice_number.replace('/', '-')}.pdf"
    return StreamingResponse(
        iter([pdf_bytes]),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_filename}"',
            "Content-Length": str(len(pdf_bytes)),
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/invoices/{invoice_id}/download")
async def download_billing_invoice_pdf(
    invoice_id: str,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    """Generate and download GST Tax Invoice PDF."""
    return await _stream_invoice_pdf(invoice_id, claims, session)


@router.get("/invoices/{invoice_id}/pdf")
async def download_billing_invoice_pdf_alias(
    invoice_id: str,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    """Download alias for legacy /pdf callers."""
    return await _stream_invoice_pdf(invoice_id, claims, session)


# ---------------------------------------------------------------------------
# Billing Profile, Usage, Entitlements, Coupons & Sanitized Methods
# ---------------------------------------------------------------------------


@router.get("/profile", response_model=APIResponse[Dict[str, Any]])
async def get_billing_profile(
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Return organization billing contact and GST tax profile."""
    require_billing_viewer(claims)
    company_id = _resolve_company_id(claims)
    company = (await session.execute(select(Company).where(Company.id == company_id))).scalar_one_or_none()
    if company is None:
        raise AppException(message="Organization not found.", status_code=status.HTTP_404_NOT_FOUND, code="COMPANY_NOT_FOUND")
    cust = await get_or_create_billing_customer(session, company=company)
    await session.commit()
    return APIResponse[Dict[str, Any]](success=True, message="Billing profile retrieved.", data=_serialize_customer(cust))


@router.patch("/profile", response_model=APIResponse[Dict[str, Any]])
async def update_billing_profile(
    payload: BillingProfileUpdateRequest,
    request: Request,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Update legal billing details and validated GSTIN for Indian GST invoicing."""
    require_billing_manager(claims)
    company_id = _resolve_company_id(claims)
    await _rate_limit_billing(request, company_id, "profile_patch", limit=20, window_seconds=60)

    company = (await session.execute(select(Company).where(Company.id == company_id))).scalar_one_or_none()
    if company is None:
        raise AppException(message="Organization not found.", status_code=status.HTTP_404_NOT_FOUND, code="COMPANY_NOT_FOUND")
    cust = await get_or_create_billing_customer(session, company=company)

    before_state = _serialize_customer(cust)
    updates = payload.model_dump(exclude_unset=True)

    # Prevent non-super-admin buyers from self-granting tax exemption
    role = _normalized_billing_role(claims)
    if "tax_exempt" in updates and role != "super_admin":
        raise AppException(
            message="Tax exemption status can only be verified and updated by Platform Administration.",
            status_code=status.HTTP_403_FORBIDDEN,
            code="TAX_EXEMPT_FORBIDDEN",
        )

    if "country" in updates:
        normalized_new_country = normalize_country_code(updates["country"])
        if normalized_new_country != normalize_country_code(cust.country):
            raise AppException(message="Billing country change requires review.", status_code=403, code="TAX_REVIEW_REQUIRED")
        updates["country"] = normalized_new_country
    if "gstin" in updates:
        try:
            updates["gstin"] = normalize_gstin(updates["gstin"])
        except ValueError as exc:
            raise AppException(message="Invalid GSTIN.", status_code=422, code="INVALID_GSTIN") from exc
        derived = derive_state_code(updates.get("state_code") or cust.state_code, updates["gstin"])
        if derived:
            updates.setdefault("state_code", derived)
            updates.setdefault("place_of_supply_state_code", derived)
    elif "state_code" in updates or "place_of_supply_state_code" in updates:
        derived = derive_state_code(updates.get("state_code"), cust.gstin)
        if derived and not updates.get("place_of_supply_state_code"):
            updates["place_of_supply_state_code"] = derived

    gstin = updates.get("gstin", cust.gstin)
    if gstin and updates.get("state_code", cust.state_code) != gstin[:2]:
        raise AppException(message="GSTIN and state do not match.", status_code=422, code="GST_STATE_MISMATCH")
    for k, v in updates.items():
        if hasattr(cust, k):
            setattr(cust, k, v)

    ip_address, user_agent = _request_ip_ua(request)
    await record_billing_audit(
        session,
        company_id=company_id,
        action="BILLING_PROFILE_UPDATED",
        resource_type="billing_customer",
        resource_id=str(cust.id),
        actor_user_id=_resolve_user_id(claims),
        actor_role=role,
        actor_email=str(claims.get("email") or ""),
        before_state=before_state,
        after_state=_serialize_customer(cust),
        ip_address=ip_address,
        user_agent=user_agent,
        gateway_mode=cust.gateway_mode,
    )
    await session.commit()
    return APIResponse[Dict[str, Any]](success=True, message="Billing profile updated.", data=_serialize_customer(cust))


@router.get("/usage", response_model=APIResponse[Dict[str, Any]])
async def get_billing_usage(
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Return real metered employee, job, AI request, and storage usage against active limits."""
    require_billing_viewer(claims)
    company_id = _resolve_company_id(claims)
    snap = await get_entitlement_snapshot(session, company_id)
    await session.commit()
    return APIResponse[Dict[str, Any]](success=True, message="Usage metrics retrieved.", data=snap)


@router.get("/entitlements", response_model=APIResponse[Dict[str, Any]])
async def get_billing_entitlements(
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Return backend-enforced feature entitlements and seat limits."""
    require_billing_viewer(claims)
    company_id = _resolve_company_id(claims)
    snap = await get_entitlement_snapshot(session, company_id)
    await session.commit()
    return APIResponse[Dict[str, Any]](success=True, message="Entitlements retrieved.", data=snap)


@router.post("/coupons/validate", response_model=APIResponse[Dict[str, Any]])
async def validate_billing_coupon(
    payload: CouponValidateRequest,
    request: Request,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    """Validate coupon eligibility and return updated authoritative quote."""
    require_billing_manager(claims)
    company_id = _resolve_company_id(claims)
    await _rate_limit_billing(request, company_id, "coupon_validate", limit=20, window_seconds=60)

    company = (await session.execute(select(Company).where(Company.id == company_id))).scalar_one_or_none()
    if company is None:
        raise AppException(message="Organization not found.", status_code=status.HTTP_404_NOT_FOUND, code="COMPANY_NOT_FOUND")

    quote = await calculate_authoritative_quote(
        session,
        company=company,
        plan_id=payload.plan_id,
        plan_code=payload.plan_code,
        billing_cycle=payload.billing_cycle,
        employee_count=payload.employee_count,
        coupon_code=payload.coupon_code,
    )
    await session.commit()
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Coupon is valid.",
        data={
            "valid": True,
            "coupon_code": quote.coupon.code if quote.coupon else payload.coupon_code.strip().upper(),
            "discount_amount_paise": quote.coupon_discount_paise,
            "quote": serialize_quote(quote),
        },
    )


@router.get("/payment-methods", response_model=APIResponse[List[Dict[str, Any]]])
async def list_verified_payment_methods(
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[List[Dict[str, Any]]]:
    """Return masked payment method metadata observed from verified Razorpay transactions (PCI DSS compliant)."""
    require_billing_viewer(claims)
    company_id = _resolve_company_id(claims)
    mode = _active_mode()
    payments = (
        await session.execute(
            select(BillingPayment)
            .where(
                BillingPayment.company_id == company_id,
                BillingPayment.gateway_mode == mode,
                BillingPayment.status.in_(
                    [
                        BillingPaymentStatus.CAPTURED.value,
                        BillingPaymentStatus.PARTIALLY_REFUNDED.value,
                        BillingPaymentStatus.REFUNDED.value,
                    ]
                ),
            )
            .order_by(desc(BillingPayment.captured_at))
            .limit(10)
        )
    ).scalars().all()

    seen: set[str] = set()
    methods: List[Dict[str, Any]] = []
    for p in payments:
        details = p.method_details_json or {}
        fingerprint = f"{p.method}:{details.get('last4') or details.get('vpa') or details.get('bank') or details.get('wallet')}"
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        methods.append(
            {
                "method": p.method,
                "details": details,
                "last_used_at": p.captured_at.isoformat() if p.captured_at else None,
            }
        )
    return APIResponse[List[Dict[str, Any]]](
        success=True,
        message="Sanitized payment methods retrieved.",
        data=methods,
    )


def _serialize_tenant_refund(refund: BillingRefund) -> Dict[str, Any]:
    return {
        "id": str(refund.id),
        "payment_id": str(refund.payment_id),
        "invoice_id": str(refund.invoice_id) if refund.invoice_id else None,
        "amount_paise": int(refund.amount_paise),
        "currency": refund.currency,
        "reason": refund.reason,
        "status": refund.status,
        "razorpay_refund_id": refund.razorpay_refund_id,
        "requested_by": str(refund.requested_by) if refund.requested_by else None,
        "approved_at": refund.approved_at.isoformat() if refund.approved_at else None,
        "processed_at": refund.processed_at.isoformat() if refund.processed_at else None,
        "created_at": refund.created_at.isoformat() if refund.created_at else None,
    }


@router.get("/refunds", response_model=APIResponse[List[Dict[str, Any]]])
async def list_billing_refunds(
    payment_id: Optional[uuid.UUID] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[List[Dict[str, Any]]]:
    """List tenant-scoped refund requests and refund statuses."""
    require_billing_viewer(claims)
    company_id = _resolve_company_id(claims)
    rows = await list_organization_refunds(
        session,
        company_id=company_id,
        payment_id=payment_id,
        limit=limit,
        offset=offset,
    )
    return APIResponse[List[Dict[str, Any]]](
        success=True,
        message="Organization refunds retrieved.",
        data=[_serialize_tenant_refund(row) for row in rows],
    )


@router.post("/refunds/request", response_model=APIResponse[Dict[str, Any]])
async def create_organization_refund_request(
    payload: TenantRefundRequest,
    request: Request,
    claims: Dict[str, Any] = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    header_idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
) -> APIResponse[Dict[str, Any]]:
    """Submit an organization refund request subject to backend refund policy."""
    require_billing_manager(claims)
    company_id = _resolve_company_id(claims)
    await _rate_limit_billing(request, company_id, "refund_request", limit=10, window_seconds=60)

    ip_address, user_agent = _request_ip_ua(request)
    refund_row = await request_organization_refund(
        session,
        company_id=company_id,
        payment_id=payload.payment_id,
        amount_paise=payload.amount_paise,
        reason=payload.reason,
        idempotency_key=payload.idempotency_key or header_idempotency_key,
        actor_user_id=_resolve_user_id(claims),
        actor_role=_normalized_billing_role(claims),
        actor_email=str(claims.get("email") or ""),
        ip_address=ip_address,
        user_agent=user_agent,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Refund request submitted for review.",
        data=_serialize_tenant_refund(refund_row),
    )


# ---------------------------------------------------------------------------
# Canonical Public HTTPS Razorpay Webhook
# ---------------------------------------------------------------------------


@router.post("/webhooks/razorpay")
async def receive_razorpay_webhook(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    x_razorpay_signature: Optional[str] = Header(default=None, alias="X-Razorpay-Signature"),
    x_razorpay_event_id: Optional[str] = Header(default=None, alias="X-Razorpay-Event-Id"),
) -> Dict[str, Any]:
    """Public HTTPS Razorpay webhook endpoint (/api/v1/billing/webhooks/razorpay).

    Exempt from browser JWT & CSRF checks; strictly verified via HMAC-SHA256 on raw request body
    using RAZORPAY_WEBHOOK_SECRET, deduplicated via X-Razorpay-Event-Id, persisted durably first,
    then dispatched asynchronously.
    """
    tenant_id_ctx.set(None)
    body_bytes = await request.body()

    safe_headers = {
        k.lower(): v
        for k, v in request.headers.items()
        if k.lower() in {"x-razorpay-event-id", "content-type", "user-agent"}
    }

    event_row, is_duplicate = await ingest_razorpay_webhook(
        session,
        body_bytes=body_bytes,
        signature_header=x_razorpay_signature,
        event_id_header=x_razorpay_event_id,
        headers_subset=safe_headers,
    )
    await session.commit()

    if not is_duplicate:
        try:
            await dispatch_billing_webhook_processing(event_row.id)
        except Exception as exc:
            # Event is already durably stored; scheduled retry task will process it cleanly.
            logger.error(
                "Webhook dispatch deferred to retry queue | event_row=%s | err=%s",
                event_row.id,
                type(exc).__name__,
            )

    return {
        "received": True,
        "duplicate": is_duplicate,
        "event_id": event_row.event_id or str(event_row.id),
        "event_type": event_row.event_type,
        "status": event_row.status,
    }
