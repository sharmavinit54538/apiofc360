"""Razorpay Payment Gateway API Router for OFC360 Platform."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Annotated, Any, Dict, List, Optional
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from sqlalchemy import desc, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.api.billing import check_admin_or_manager, require_billing_manager, require_billing_viewer
from app.core.exceptions import AppException, DatabaseException
from app.core.rate_limiter import rate_limit_check
from app.db.base import tenant_id_ctx
from app.db.database import DatabaseUnavailableError, get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.company import Company
from app.models.payment import PaymentStatus, PaymentTransaction
from app.models.subscription import Subscription
from app.models.subscription_plan import SubscriptionPlan
from app.schemas.auth import APIResponse
from app.schemas.payment_schemas import (
    CreateOrderPayload,
    CreateOrderResponseData,
    PaymentHistoryPaginationData,
    PaymentTransactionResponseData,
    PlanDetail,
    VerifyPaymentPayload,
)
from app.services.payment_evidence import capture_problem, provider_timestamp
from app.services.razorpay_service import razorpay_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/payments", tags=["Payments & Checkout"])


def _build_create_order_response(
    txn: PaymentTransaction,
    *,
    plan_code: str,
    plan_name: str,
) -> CreateOrderResponseData:
    """Serialize a persisted PaymentTransaction into the create-order response DTO."""
    base_amt = float(txn.base_amount) if txn.base_amount is not None else float(txn.amount)
    discount_amt = float(txn.discount_amount or 0.0)
    tax_amt = float(txn.tax_amount or 0.0)
    total_amt = float(txn.total_amount) if txn.total_amount is not None else float(txn.amount)
    subtotal_amt = round(max(0.0, base_amt - discount_amt), 2)
    created_iso = txn.created_at.isoformat() if txn.created_at else datetime.now(timezone.utc).isoformat()
    return CreateOrderResponseData(
        payment_id=str(txn.id),
        transaction_id=str(txn.id),
        order_id=txn.razorpay_order_id,
        razorpay_order_id=txn.razorpay_order_id,
        amount=txn.amount_paise,
        amount_paise=txn.amount_paise,
        base_amount=base_amt,
        subtotal=subtotal_amt,
        discount_amount=discount_amt,
        tax_amount=tax_amt,
        gst_amount=tax_amt,
        final_amount=total_amt,
        total_amount=total_amt,
        currency=txn.currency,
        key_id=razorpay_service.key_id,
        razorpay_key_id=razorpay_service.key_id,
        plan_id=txn.plan_id,
        plan_code=plan_code,
        plan_name=plan_name,
        employee_count=int(txn.employee_count or 50),
        billing_cycle=txn.billing_cycle,
        receipt=txn.receipt or "",
        checkout_reference=txn.checkout_reference or str(txn.id),
        status=txn.status,
        created_at=created_iso,
    )


def _serialize_transaction(txn: PaymentTransaction) -> PaymentTransactionResponseData:
    metadata = txn.payment_metadata or {}
    return PaymentTransactionResponseData(
        id=str(txn.id),
        company_id=str(txn.company_id),
        user_id=str(txn.user_id) if txn.user_id else None,
        plan_id=txn.plan_id,
        plan_code=txn.plan_code or metadata.get("plan_code"),
        plan_name=txn.plan_name or metadata.get("plan_name"),
        checkout_reference=txn.checkout_reference or metadata.get("checkout_reference"),
        receipt=txn.receipt or metadata.get("receipt"),
        employee_count=txn.employee_count or metadata.get("employee_count"),
        billing_cycle=txn.billing_cycle,
        razorpay_order_id=txn.razorpay_order_id,
        razorpay_payment_id=txn.razorpay_payment_id,
        base_amount=float(txn.base_amount) if txn.base_amount is not None else None,
        discount_amount=float(txn.discount_amount or 0.0),
        tax_amount=float(txn.tax_amount or 0.0),
        total_amount=float(txn.total_amount) if txn.total_amount is not None else float(txn.amount),
        amount=txn.amount,
        amount_paise=txn.amount_paise,
        currency=txn.currency,
        status=txn.status,
        payment_method=txn.payment_method,
        failure_reason=txn.failure_reason,
        created_at=txn.created_at.isoformat() if txn.created_at else "",
        updated_at=txn.updated_at.isoformat() if txn.updated_at else "",
    )


# ── Helper: Activate company subscription ONLY after verified capture ───────
async def activate_subscription_for_company(
    session: AsyncSession,
    company: Company,
    plan_dict: Dict[str, Any],
    billing_cycle: str,
    payment_id: str,
    order_id: str,
    amount: float,
    currency: str = "INR",
    employee_count: Optional[int] = None,
) -> tuple[Optional[Subscription], datetime]:
    """Synchronize both PostgreSQL Subscription model and Company hr_settings."""
    now = datetime.now(timezone.utc)
    cycle = billing_cycle.lower()
    days_to_add = 365 if cycle in {"yearly", "annual", "year"} else 30
    expires_at = now + timedelta(days=days_to_add)

    sub_stmt = (
        select(Subscription)
        .where(Subscription.company_id == company.id)
        .execution_options(bypass_tenant=True)
    )
    sub_res = await session.execute(sub_stmt)
    subscription = sub_res.scalar_one_or_none()

    if any(
        invoice.get("razorpay_payment_id") == payment_id
        for invoice in ((company.hr_settings or {}).get("billing") or {}).get("invoices", [])
    ):
        existing_expiry = getattr(subscription, "access_expires_at", None) or expires_at
        return subscription, existing_expiry

    seats = int(employee_count or plan_dict.get("seats") or plan_dict.get("included_employees") or 50)
    mrr_value = float(amount) / (12 if days_to_add == 365 else 1)

    if not subscription:
        subscription = Subscription(
            company_id=company.id,
            plan=plan_dict["name"],
            access_status="ACTIVE",
            access_type="FULL",
            payment_status="PAID",
            access_source="RAZORPAY_PAYMENT",
            access_granted_by="System (Razorpay)",
            access_granted_at=now,
            access_expires_at=expires_at,
            mrr=mrr_value,
        )
        session.add(subscription)
    else:
        subscription.plan = plan_dict["name"]
        subscription.access_status = "ACTIVE"
        subscription.access_type = "FULL"
        subscription.payment_status = "PAID"
        subscription.access_source = "RAZORPAY_PAYMENT"
        subscription.access_granted_by = "System (Razorpay)"
        subscription.access_granted_at = now
        subscription.access_expires_at = expires_at
        subscription.mrr = mrr_value
        session.add(subscription)

    hr_settings = dict(company.hr_settings or {})
    billing = dict(hr_settings.get("billing") or {})

    billing["currentPlan"] = plan_dict["name"]
    billing["planCode"] = plan_dict.get("plan_code") or plan_dict["plan_id"]
    billing["billingCycle"] = cycle
    billing["seats"] = seats
    billing["nextBillingDate"] = expires_at.strftime("%Y-%m-%d")

    invoices = list(billing.get("invoices") or [])
    invoice_number = f"INV-{now.strftime('%Y%m')}-{uuid.uuid4().hex[:6].upper()}"
    new_invoice = {
        "id": invoice_number,
        "invoice_number": invoice_number,
        "status": "paid",
        "amount": amount,
        "currency": currency,
        "plan_name": plan_dict["name"],
        "employee_count": seats,
        "razorpay_payment_id": payment_id,
        "razorpay_order_id": order_id,
        "invoice_date": now.isoformat(),
        "paid_at": now.isoformat(),
        "due_date": expires_at.isoformat(),
        "pdf_url": f"/api/v1/billing/invoices/{invoice_number}/pdf",
    }
    invoices.insert(0, new_invoice)
    billing["invoices"] = invoices

    billing["subscription"] = {
        "subscription_id": f"sub_{company.id.hex[:12]}",
        "plan_name": plan_dict["name"],
        "plan_code": plan_dict.get("plan_code") or plan_dict["plan_id"],
        "status": "active",
        "billing_cycle": cycle,
        "price": amount,
        "currency": currency,
        "start_date": now.isoformat(),
        "current_period_start": now.isoformat(),
        "current_period_end": expires_at.isoformat(),
        "next_billing_date": expires_at.strftime("%Y-%m-%d"),
        "cancel_at_period_end": False,
        "total_seats": seats,
        "employee_limit": seats,
        "features": plan_dict.get("features", []),
    }

    hr_settings["billing"] = billing
    company.hr_settings = hr_settings
    flag_modified(company, "hr_settings")
    return subscription, expires_at


async def _credit_capture(
    session: AsyncSession,
    transaction: PaymentTransaction,
    payment: dict,
    *,
    event_time: Any = None,
    source: str = "provider_api",
) -> bool:
    """Caller holds the transaction lock; the company lock serializes invoices."""
    metadata = dict(transaction.payment_metadata or {})
    if (metadata.get("capture") or {}).get("validated"):
        return False

    company = (
        await session.execute(
            select(Company)
            .where(Company.id == transaction.company_id)
            .with_for_update()
            .execution_options(bypass_tenant=True, populate_existing=True)
        )
    ).scalar_one_or_none()
    if company is None:
        raise HTTPException(status_code=409, detail="Payment company no longer exists.")

    plan_row = await razorpay_service.resolve_plan(
        session,
        plan_id=transaction.plan_id,
        plan_code=transaction.plan_code,
        allow_inactive=True,
    )
    plan_dict = razorpay_service.serialize_plan(plan_row)
    sub, expires_at = await activate_subscription_for_company(
        session,
        company,
        plan_dict,
        transaction.billing_cycle,
        payment["id"],
        transaction.razorpay_order_id,
        float(transaction.total_amount if transaction.total_amount is not None else transaction.amount),
        transaction.currency,
        employee_count=max(transaction.employee_count or 0, metadata.get("included_employees") or 0),
    )
    transaction.razorpay_payment_id = payment["id"]
    transaction.status = PaymentStatus.CAPTURED.value
    transaction.payment_method = payment.get("method")
    transaction.failure_reason = None
    metadata["capture"] = {
        "validated": True,
        "payment_id": payment["id"],
        "source": source,
        "amount_paise": payment["amount"],
        "currency": payment["currency"],
        "occurred_at": provider_timestamp(event_time),
        "date_basis": "provider_event" if event_time else "provider_confirmation",
        "subscription_id": str(sub.id) if sub and getattr(sub, "id", None) else f"sub_{company.id.hex[:12]}",
        "next_billing_date": expires_at.strftime("%Y-%m-%d"),
    }
    transaction.payment_metadata = metadata
    return True


# ===========================================================================
# 1. Plans Catalog Endpoint
# ===========================================================================

@router.get("/plans")
async def get_plans(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[List[PlanDetail]]:
    """Return all active subscription plans from database pricing configuration."""
    try:
        plans = await razorpay_service.list_plans(session, include_inactive=False)
    except (DatabaseUnavailableError, SQLAlchemyError) as exc:
        logger.error("Database failure loading subscription plans: %s", type(exc).__name__)
        raise DatabaseException(message="Unable to load subscription pricing plans.") from exc

    return APIResponse[List[PlanDetail]](
        success=True,
        message="Subscription plans retrieved successfully.",
        data=[PlanDetail(**p) for p in plans],
        errors=None,
    )


# ===========================================================================
# 2. Create Order Endpoint
# ===========================================================================

@router.post("/create-order")
async def create_order(
    payload: CreateOrderPayload,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    x_idempotency_key: Annotated[Optional[str], Header(alias="X-Idempotency-Key")] = None,
    request: Request = None,
) -> APIResponse[CreateOrderResponseData]:
    """Create a Razorpay payment order for a selected subscription plan.

    Validates plan_id/plan_code against database pricing, calculates taxes & discounts
    server-side, enforces duplicate-order prevention, reconciles ambiguous failures,
    and stores full transaction breakdown without activating the subscription prematurely.
    """
    require_billing_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise AppException(
            message="No company association found. User must belong to an active organization.",
            status_code=status.HTTP_403_FORBIDDEN,
            code="COMPANY_ASSOCIATION_REQUIRED",
        )

    company_id = uuid.UUID(str(co_id_str))
    if request is not None:
        await rate_limit_check(f"payments_create_order:{company_id}", request, limit=15, window_seconds=60, fail_open=True)
    if payload.organization_id and uuid.UUID(payload.organization_id) != company_id:
        raise AppException(
            message="Requested organization does not match authenticated company.",
            status_code=status.HTTP_403_FORBIDDEN,
            code="ORGANIZATION_MISMATCH",
        )

    user_id_str = claims.get("sub")
    user_id = uuid.UUID(str(user_id_str)) if user_id_str else None

    # 1. Validate company, plan catalog, and idempotency key from database
    try:
        company = (
            await session.execute(select(Company).where(Company.id == company_id))
        ).scalar_one_or_none()
        if not company:
            raise AppException(
                message="Company not found.",
                status_code=status.HTTP_404_NOT_FOUND,
                code="COMPANY_NOT_FOUND",
            )

        plan = await razorpay_service.resolve_plan(
            session,
            plan_id=payload.plan_id,
            plan_code=payload.plan_code,
        )
        if plan.is_custom:
            raise AppException(
                message="Please contact sales for a custom plan.",
                status_code=400, code="CUSTOM_PLAN_REQUIRES_SALES",
            )
        pricing = razorpay_service.calculate_pricing(
            plan,
            employee_count=payload.resolved_employee_count,
            billing_cycle=payload.billing_cycle,
        )

        if payload.expected_amount_paise is not None and payload.expected_amount_paise != pricing.amount_paise:
            raise AppException(
                message="Pricing has changed. Refresh the page and review the new total before paying.",
                status_code=409, code="PRICE_CHANGED",
            )
        if pricing.amount_paise > 2_147_483_647:  # payment_transactions.amount_paise is INTEGER
            raise AppException(
                message="Please contact sales for an order of this size.",
                status_code=400, code="ORDER_AMOUNT_TOO_LARGE",
            )
        raw_idem = (x_idempotency_key or payload.checkout_reference or "").strip()[:120]
        if raw_idem:
            existing_txn = (
                await session.execute(
                    select(PaymentTransaction).where(
                        PaymentTransaction.company_id == company_id,
                        PaymentTransaction.checkout_reference == raw_idem,
                    )
                )
            ).scalar_one_or_none()
            if existing_txn is not None:
                if existing_txn.status == PaymentStatus.CAPTURED.value:
                    raise AppException(
                        message="This checkout reference has already been paid.",
                        status_code=status.HTTP_409_CONFLICT,
                        code="ORDER_ALREADY_PAID",
                    )
                if (
                    existing_txn.plan_id != pricing.plan_id
                    or existing_txn.billing_cycle != pricing.billing_cycle
                    or int(existing_txn.employee_count or pricing.employee_count) != pricing.employee_count
                    or existing_txn.amount_paise != pricing.amount_paise
                    or existing_txn.gateway_mode != razorpay_service.detected_mode
                ):
                    raise AppException(
                        message="Idempotency key already used for a different checkout configuration.",
                        status_code=status.HTTP_409_CONFLICT,
                        code="IDEMPOTENCY_KEY_CONFLICT",
                    )
                if existing_txn.status != PaymentStatus.CREATED.value:
                    raise AppException(
                        message="This order has already been attempted. Check payment history.",
                        status_code=409, code="CHECKOUT_ALREADY_ATTEMPTED",
                    )
                if existing_txn.status == PaymentStatus.CREATED.value:
                    logger.info(
                        "Returning existing idempotent Razorpay order %s for company=%s checkout_ref=%s",
                        existing_txn.razorpay_order_id,
                        company_id,
                        raw_idem,
                    )
                    return APIResponse[CreateOrderResponseData](
                        success=True,
                        message="Razorpay payment order retrieved idempotently.",
                        data=_build_create_order_response(
                            existing_txn,
                            plan_code=existing_txn.plan_code or pricing.plan_code,
                            plan_name=existing_txn.plan_name or pricing.plan_name,
                        ),
                        errors=None,
                    )
    except AppException:
        raise
    except (DatabaseUnavailableError, SQLAlchemyError) as exc:
        logger.error("Database failure preparing payment order: %s", type(exc).__name__)
        raise DatabaseException(message="Unable to validate subscription order against database.") from exc

    # 2. Generate internal payment ID, receipt (<= 40 chars), and checkout reference
    internal_payment_id = uuid.uuid4()
    checkout_ref = raw_idem or f"chk_{internal_payment_id.hex}"
    receipt = razorpay_service.sanitize_receipt(f"rcpt_{internal_payment_id.hex[:16]}")
    notes = {
        "payment_id": str(internal_payment_id),
        "company_id": str(company_id),
        "company_name": company.name,
        "plan_id": pricing.plan_id,
        "plan_code": pricing.plan_code,
        "plan_name": pricing.plan_name,
        "employee_count": str(pricing.employee_count),
        "billing_cycle": pricing.billing_cycle,
        "base_amount_inr": str(pricing.base_amount),
        "discount_amount_inr": str(pricing.discount_amount),
        "tax_amount_inr": str(pricing.tax_amount),
        "total_amount_inr": str(pricing.total_amount),
        "checkout_reference": checkout_ref,
    }

    # 3. Create Razorpay order (validates credentials/mode, timeout, reconciliation)
    order_data = await razorpay_service.create_order_async(
        amount_paise=pricing.amount_paise,
        currency=pricing.currency,
        receipt=receipt,
        notes=notes,
    )
    razorpay_order_id = str(order_data.get("id") or "").strip()
    if (
        not razorpay_order_id.startswith("order_")
        or order_data.get("amount") != pricing.amount_paise
        or order_data.get("currency") != pricing.currency
        or order_data.get("receipt") != receipt
    ):
        raise AppException(
            message="Payment gateway order did not match the requested purchase.",
            status_code=status.HTTP_502_BAD_GATEWAY,
            code="RAZORPAY_INVALID_RESPONSE",
        )

    # 4. Persist order transaction in DB (NEVER activate subscription yet)
    transaction = PaymentTransaction(
        id=internal_payment_id,
        company_id=company_id,
        user_id=user_id,
        plan_id=pricing.plan_id,
        plan_code=pricing.plan_code,
        plan_name=pricing.plan_name,
        checkout_reference=checkout_ref if raw_idem else f"chk_{internal_payment_id.hex}",
        receipt=receipt,
        employee_count=pricing.employee_count,
        billing_cycle=pricing.billing_cycle,
        razorpay_order_id=razorpay_order_id,
        base_amount=pricing.base_amount,
        discount_amount=pricing.discount_amount,
        tax_amount=pricing.tax_amount,
        total_amount=pricing.total_amount,
        amount=float(pricing.total_amount),
        amount_paise=pricing.amount_paise,
        currency=pricing.currency,
        status=PaymentStatus.CREATED.value,
        gateway_mode=razorpay_service.detected_mode,
        payment_metadata={
            "plan_code": pricing.plan_code,
            "plan_name": pricing.plan_name,
            "employee_count": pricing.employee_count,
            "included_employees": pricing.included_employees,
            "extra_employees": pricing.extra_employees,
            "tax_rate_percent": float(pricing.tax_rate_percent),
            "checkout_reference": checkout_ref,
            "receipt": receipt,
            "notes": notes,
        },
    )
    try:
        session.add(transaction)
        await session.commit()
        await session.refresh(transaction)
    except IntegrityError as exc:
        await session.rollback()
        if raw_idem:
            winner = (
                await session.execute(
                    select(PaymentTransaction).where(
                        PaymentTransaction.company_id == company_id,
                        PaymentTransaction.checkout_reference == raw_idem,
                    )
                )
            ).scalar_one_or_none()
            if (
                winner is not None and winner.status == PaymentStatus.CREATED.value
                and winner.amount_paise == pricing.amount_paise and winner.plan_id == pricing.plan_id
                and winner.employee_count == pricing.employee_count and winner.billing_cycle == pricing.billing_cycle
                and winner.gateway_mode == razorpay_service.detected_mode
            ):
                return APIResponse[CreateOrderResponseData](
                    success=True,
                    message="Razorpay payment order retrieved idempotently.",
                    data=_build_create_order_response(
                        winner,
                        plan_code=winner.plan_code or pricing.plan_code,
                        plan_name=winner.plan_name or pricing.plan_name,
                    ),
                    errors=None,
                )
        logger.critical(
            "Database IntegrityError after Razorpay order %s created (receipt=%s, company=%s): %s",
            razorpay_order_id,
            receipt,
            company_id,
            type(exc).__name__,
        )
        raise DatabaseException(message="Unable to store payment order due to conflicting checkout state.") from exc
    except (DatabaseUnavailableError, SQLAlchemyError) as exc:
        await session.rollback()
        logger.critical(
            "Database failure persisting Razorpay order %s (receipt=%s, company=%s, amount_paise=%d): %s",
            razorpay_order_id,
            receipt,
            company_id,
            pricing.amount_paise,
            type(exc).__name__,
        )
        raise DatabaseException(message="Unable to persist payment order. Please try again.") from exc

    return APIResponse[CreateOrderResponseData](
        success=True,
        message="Razorpay payment order created successfully.",
        data=_build_create_order_response(
            transaction,
            plan_code=pricing.plan_code,
            plan_name=pricing.plan_name,
        ),
        errors=None,
    )


# ===========================================================================
# 3. Verify Payment Endpoint
# ===========================================================================

@router.post("/verify")
async def verify_payment(
    payload: VerifyPaymentPayload,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    request: Request = None,
) -> APIResponse[Dict[str, Any]]:
    """Verify completed Razorpay payment using HMAC-SHA256 signature + provider status.

    Activates subscription ONLY after cryptographic signature and gateway capture verification succeed.
    """
    require_billing_manager(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise AppException(
            message="No company association found.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    company_id = uuid.UUID(str(co_id_str))
    if request is not None:
        await rate_limit_check(f"payments_verify:{company_id}", request, limit=30, window_seconds=60, fail_open=True)

    transaction = (
        await session.execute(
            select(PaymentTransaction)
            .where(PaymentTransaction.razorpay_order_id == payload.razorpay_order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if transaction is None:
        raise AppException(message="Payment transaction not found.", status_code=404)
    if transaction.company_id != company_id:
        raise AppException(message="This order does not belong to your organization.", status_code=403)

    if not razorpay_service.verify_payment_signature(
        razorpay_order_id=transaction.razorpay_order_id,
        razorpay_payment_id=payload.razorpay_payment_id,
        razorpay_signature=payload.razorpay_signature,
    ):
        raise AppException(message="Payment verification failed: Invalid signature.", status_code=400)

    if transaction.razorpay_payment_id and transaction.razorpay_payment_id != payload.razorpay_payment_id:
        raise AppException(message="Order already associated with another payment.", status_code=409)

    metadata = transaction.payment_metadata or {}
    capture_meta = metadata.get("capture") or {}
    already_credited = bool(capture_meta.get("validated")) or (
        transaction.status == PaymentStatus.CAPTURED.value
        and transaction.razorpay_payment_id == payload.razorpay_payment_id
    )
    if transaction.status == PaymentStatus.REFUNDED.value or already_credited:
        return APIResponse[Dict[str, Any]](
            success=True,
            message="Payment has already been verified and processed.",
            data={
                "transaction_id": str(transaction.id),
                "transaction_reference": str(transaction.id),
                "order_id": transaction.razorpay_order_id,
                "razorpay_order_id": transaction.razorpay_order_id,
                "payment_id": transaction.razorpay_payment_id,
                "razorpay_payment_id": transaction.razorpay_payment_id,
                "status": transaction.status,
                "plan_id": transaction.plan_id,
                "plan_code": transaction.plan_code or metadata.get("plan_code"),
                "plan_name": transaction.plan_name or metadata.get("plan_name"),
                "employee_count": transaction.employee_count or metadata.get("employee_count"),
                "amount": transaction.amount,
                "verified_amount": float(transaction.total_amount or transaction.amount),
                "currency": transaction.currency,
                "subscription_id": capture_meta.get("subscription_id"),
                "subscription_status": "active" if transaction.status == PaymentStatus.CAPTURED.value else transaction.status.lower(),
                "next_billing_date": capture_meta.get("next_billing_date"),
                "paid_at": capture_meta.get("occurred_at"),
            },
            errors=None,
        )

    duplicate = (
        await session.execute(
            select(PaymentTransaction)
            .where(
                PaymentTransaction.razorpay_payment_id == payload.razorpay_payment_id,
                PaymentTransaction.id != transaction.id,
            )
            .execution_options(bypass_tenant=True)
        )
    ).scalar_one_or_none()
    if duplicate:
        raise AppException(message="Duplicate payment ID.", status_code=409)

    try:
        payment = await razorpay_service.fetch_payment_async(payload.razorpay_payment_id)
    except Exception:
        logger.warning("Provider confirmation unavailable for order %s", transaction.razorpay_order_id)
        payment = {}

    problem = (
        capture_problem(transaction, payment, payload.razorpay_payment_id)
        if payment
        else "Provider confirmation is unavailable."
    )
    if problem:
        transaction.status = PaymentStatus.PENDING.value
        transaction.failure_reason = problem
        await session.commit()
        return APIResponse[Dict[str, Any]](
            success=True,
            message="Payment is pending provider confirmation.",
            data={
                "transaction_id": str(transaction.id),
                "order_id": transaction.razorpay_order_id,
                "razorpay_order_id": transaction.razorpay_order_id,
                "payment_id": payload.razorpay_payment_id,
                "razorpay_payment_id": payload.razorpay_payment_id,
                "status": transaction.status,
                "reason": problem,
                "plan_id": transaction.plan_id,
                "plan_code": transaction.plan_code or metadata.get("plan_code"),
                "plan_name": transaction.plan_name or metadata.get("plan_name"),
                "employee_count": transaction.employee_count or metadata.get("employee_count"),
                "amount": transaction.amount,
                "currency": transaction.currency,
            },
            errors=None,
        )

    transaction.razorpay_signature = payload.razorpay_signature
    await _credit_capture(session, transaction, payment)
    await session.commit()

    updated_meta = transaction.payment_metadata or {}
    updated_capture = updated_meta.get("capture") or {}
    plan_row = await razorpay_service.resolve_plan(
        session,
        plan_id=transaction.plan_id,
        plan_code=transaction.plan_code,
        allow_inactive=True,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Payment verified and subscription activated successfully.",
        data={
            "transaction_id": str(transaction.id),
            "transaction_reference": str(transaction.id),
            "order_id": transaction.razorpay_order_id,
            "razorpay_order_id": transaction.razorpay_order_id,
            "payment_id": transaction.razorpay_payment_id,
            "razorpay_payment_id": transaction.razorpay_payment_id,
            "status": transaction.status,
            "plan_id": transaction.plan_id,
            "plan_code": plan_row.plan_code,
            "plan_name": plan_row.name,
            "employee_count": transaction.employee_count or plan_row.included_employees,
            "amount": transaction.amount,
            "verified_amount": float(transaction.total_amount or transaction.amount),
            "currency": transaction.currency,
            "subscription_id": updated_capture.get("subscription_id"),
            "subscription_status": "active",
            "next_billing_date": updated_capture.get("next_billing_date"),
            "paid_at": updated_capture.get("occurred_at"),
        },
        errors=None,
    )


# ===========================================================================
# 4. Webhook Endpoint
# ===========================================================================

@router.post("/webhook")
async def handle_razorpay_webhook(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    x_razorpay_signature: Annotated[Optional[str], Header(alias="X-Razorpay-Signature")] = None,
) -> Dict[str, Any]:
    """Handle server-to-server Razorpay webhooks with signature verification and idempotency."""
    tenant_id_ctx.set(None)
    body_bytes = await request.body()
    if not x_razorpay_signature:
        logger.warning("Razorpay webhook received without X-Razorpay-Signature header.")
        raise HTTPException(status_code=400, detail="Missing X-Razorpay-Signature header.")

    if not razorpay_service.verify_webhook_signature(body_bytes, x_razorpay_signature):
        logger.error("Razorpay webhook signature verification failed.")
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")

    try:
        event_data = json.loads(body_bytes.decode("utf-8"))
    except Exception as exc:
        logger.error("Failed to parse Razorpay webhook JSON: %s", str(exc))
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")

    event_type = event_data.get("event")
    logger.info("Processing verified Razorpay webhook event: %s", event_type)
    payload_entity = event_data.get("payload", {})

    payment = payload_entity.get("payment", {}).get("entity", {})
    refund = payload_entity.get("refund", {}).get("entity", {})
    order_id = payment.get("order_id")
    payment_id = payment.get("id") or refund.get("payment_id")
    if event_type not in {"payment.captured", "order.paid", "payment.failed", "refund.created", "refund.processed", "refund.failed"}:
        return {"status": "ok", "event": event_type, "processed": False}

    if order_id:
        condition = PaymentTransaction.razorpay_order_id == order_id
    elif payment_id:
        condition = PaymentTransaction.razorpay_payment_id == payment_id
    else:
        raise HTTPException(status_code=400, detail="Webhook is missing its payment identity.")

    txn = (
        await session.execute(
            select(PaymentTransaction)
            .where(condition)
            .with_for_update()
            .execution_options(bypass_tenant=True, populate_existing=True)
        )
    ).scalar_one_or_none()
    if txn is None:
        return {"status": "ok", "event": event_type, "processed": False}
    if txn.razorpay_payment_id and txn.razorpay_payment_id != payment_id:
        raise HTTPException(status_code=409, detail="Payment does not match this transaction.")

    metadata = dict(txn.payment_metadata or {})
    if event_type in {"payment.captured", "order.paid"}:
        problem = capture_problem(txn, payment, payment_id)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        duplicate = (
            await session.execute(
                select(PaymentTransaction)
                .where(
                    PaymentTransaction.razorpay_payment_id == payment_id,
                    PaymentTransaction.id != txn.id,
                )
                .execution_options(bypass_tenant=True)
            )
        ).scalar_one_or_none()
        if duplicate:
            raise HTTPException(status_code=409, detail="Duplicate payment ID.")
        if txn.status != PaymentStatus.REFUNDED.value and not any(
            item.get("status") == "processed" for item in (metadata.get("refunds") or {}).values()
        ):
            await _credit_capture(session, txn, payment, event_time=event_data.get("created_at"), source="signed_webhook")
    elif event_type == "payment.failed":
        if txn.status not in {PaymentStatus.CAPTURED.value, PaymentStatus.REFUNDED.value}:
            txn.status = PaymentStatus.FAILED.value
            txn.failure_reason = payment.get("error_description") or "Payment failed at gateway."
    else:
        refund_id, amount = refund.get("id"), refund.get("amount")
        if (
            not refund_id
            or refund.get("payment_id") != payment_id
            or refund.get("currency", "").upper() != txn.currency.upper()
            or isinstance(amount, bool)
            or not isinstance(amount, int)
            or amount <= 0
            or amount > txn.amount_paise
        ):
            raise HTTPException(status_code=400, detail="Refund evidence does not match the payment.")
        refunds = dict(metadata.get("refunds") or {})
        existing = refunds.get(refund_id)
        if existing and (existing["amount_paise"] != amount or existing["currency"] != txn.currency):
            raise HTTPException(status_code=409, detail="Conflicting refund evidence.")
        state = (
            "processed"
            if event_type == "refund.processed" and refund.get("status") == "processed"
            else ("failed" if event_type == "refund.failed" else "pending")
        )
        if not existing or existing["status"] != "processed":
            refunds[refund_id] = {
                "amount_paise": amount,
                "currency": txn.currency,
                "status": state,
                "occurred_at": provider_timestamp(event_data.get("created_at")),
                "source": "signed_webhook",
            }
        refunded = sum(item["amount_paise"] for item in refunds.values() if item["status"] == "processed")
        if refunded > txn.amount_paise:
            raise HTTPException(status_code=409, detail="Refunds exceed the captured amount.")
        txn.razorpay_payment_id = payment_id
        metadata["refunds"] = refunds
        txn.payment_metadata = metadata
        if refunded == txn.amount_paise:
            txn.status = PaymentStatus.REFUNDED.value

    await session.commit()
    return {"status": "ok", "event": event_type, "processed": True}


# ===========================================================================
# 5. Payment History & Details Endpoints
# ===========================================================================

@router.get("/history")
async def get_payment_history(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
) -> APIResponse[PaymentHistoryPaginationData]:
    """Return paginated list of payment transactions strictly for the authenticated company."""
    require_billing_viewer(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise AppException(
            message="No company association found.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    company_id = uuid.UUID(str(co_id_str))

    count_stmt = select(func.count(PaymentTransaction.id)).where(
        PaymentTransaction.company_id == company_id
    )
    total = (await session.execute(count_stmt)).scalar() or 0

    offset = (page - 1) * page_size
    stmt = (
        select(PaymentTransaction)
        .where(PaymentTransaction.company_id == company_id)
        .order_by(desc(PaymentTransaction.created_at))
        .offset(offset)
        .limit(page_size)
    )
    txns = (await session.execute(stmt)).scalars().all()
    items = [_serialize_transaction(t) for t in txns]
    total_pages = (total + page_size - 1) // page_size if page_size > 0 else 1

    return APIResponse[PaymentHistoryPaginationData](
        success=True,
        message="Payment history retrieved successfully.",
        data=PaymentHistoryPaginationData(
            items=items,
            page=page,
            page_size=page_size,
            total=total,
            pages=total_pages,
        ),
        errors=None,
    )


@router.get("/{payment_id}")
async def get_payment_details(
    payment_id: str,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[PaymentTransactionResponseData]:
    """Fetch details of a single payment transaction by internal ID, Razorpay payment ID, or order ID."""
    require_billing_viewer(claims)
    co_id_str = claims.get("company_id")
    if not co_id_str:
        raise AppException(
            message="No company association found.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    company_id = uuid.UUID(str(co_id_str))

    stmt = select(PaymentTransaction).where(PaymentTransaction.company_id == company_id)
    try:
        txn_uuid = uuid.UUID(payment_id)
        stmt = stmt.where(PaymentTransaction.id == txn_uuid)
    except ValueError:
        stmt = stmt.where(
            (PaymentTransaction.razorpay_payment_id == payment_id)
            | (PaymentTransaction.razorpay_order_id == payment_id)
        )

    txn = (await session.execute(stmt)).scalar_one_or_none()
    if not txn:
        raise AppException(
            message="Payment transaction not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    return APIResponse[PaymentTransactionResponseData](
        success=True,
        message="Payment details retrieved successfully.",
        data=_serialize_transaction(txn),
        errors=None,
    )
