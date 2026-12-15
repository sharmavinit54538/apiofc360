"""Idempotent billing email notification service using OFC360 SMTP and Celery workers."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Dict, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.billing import BillingCustomer, BillingNotificationLog
from app.models.company import Company
from app.models.user import User, UserRole
from app.services.email_service import _render_template
from app.workers.notification_tasks import dispatch_send_email

logger = logging.getLogger(__name__)

BILLING_EMAIL_TEMPLATES: Dict[str, tuple[str, str]] = {
    "trial_started": ("billing_trial_started.html", "Welcome to OFC360 — Your Trial Has Started"),
    "trial_expiring": ("billing_trial_expiring.html", "Action Required: Your OFC360 Trial Is Expiring Soon"),
    "payment_successful": ("billing_payment_successful.html", "Payment Received — OFC360 Billing Receipt"),
    "payment_failed": ("billing_payment_failed.html", "Payment Failed — Action Required for Your OFC360 Plan"),
    "subscription_activated": ("billing_subscription_activated.html", "Your OFC360 Subscription Is Active"),
    "upcoming_renewal": ("billing_upcoming_renewal.html", "Upcoming OFC360 Subscription Renewal Notice"),
    "subscription_renewed": ("billing_subscription_renewed.html", "Your OFC360 Subscription Has Renewed"),
    "subscription_cancelled": ("billing_subscription_cancelled.html", "OFC360 Subscription Cancellation Confirmation"),
    "invoice_generated": ("billing_invoice_generated.html", "Your OFC360 Tax Invoice Is Ready"),
    "refund_initiated": ("billing_refund_initiated.html", "OFC360 Refund Initiated"),
    "refund_completed": ("billing_refund_completed.html", "OFC360 Refund Processed"),
}

_SENSITIVE_CONTEXT_KEYS = {
    "card_number",
    "cvv",
    "pin",
    "upi_pin",
    "secret",
    "key_secret",
    "webhook_secret",
    "password",
    "token",
    "signature",
}


async def _resolve_billing_recipient(
    session: AsyncSession,
    company_id: uuid.UUID,
    gateway_mode: Optional[str] = None,
) -> Optional[str]:
    cust_stmt = select(BillingCustomer).where(BillingCustomer.company_id == company_id)
    if gateway_mode:
        cust_stmt = cust_stmt.where(BillingCustomer.gateway_mode == gateway_mode)
    customer = (await session.execute(cust_stmt)).scalars().first()
    if customer and customer.billing_email:
        return customer.billing_email.strip()

    owner = (
        await session.execute(
            select(User)
            .where(
                User.company_id == company_id,
                User.is_active.is_(True),
                (User.is_deleted.is_(False) | User.is_deleted.is_(None)),
                User.role.in_([UserRole.ORG_OWNER, UserRole.HR_ADMIN, UserRole.FINANCE_ADMIN]),
            )
            .order_by(User.created_at.asc())
        )
    ).scalars().first()
    return owner.email if owner and owner.email else None


async def send_billing_email(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    event_type: str,
    dedupe_key: str,
    context: Dict[str, Any],
    recipient_email: Optional[str] = None,
    gateway_mode: Optional[str] = None,
) -> Optional[BillingNotificationLog]:
    """Render and dispatch an idempotent billing email without leaking payment secrets."""
    if event_type not in BILLING_EMAIL_TEMPLATES:
        logger.warning("Unknown billing email event_type=%s", event_type)
        return None

    existing = (
        await session.execute(
            select(BillingNotificationLog).where(BillingNotificationLog.dedupe_key == dedupe_key)
        )
    ).scalar_one_or_none()
    if existing is not None and existing.status == "SENT":
        return existing

    email = recipient_email or await _resolve_billing_recipient(session, company_id, gateway_mode=gateway_mode)
    if not email:
        logger.info("Skipping billing email %s for company=%s: no recipient email resolved.", event_type, company_id)
        return None

    company = await session.get(Company, company_id)
    template_file, default_subject = BILLING_EMAIL_TEMPLATES[event_type]
    safe_ctx = {
        k: v
        for k, v in (context or {}).items()
        if str(k).lower() not in _SENSITIVE_CONTEXT_KEYS
    }
    safe_ctx.setdefault("company_name", company.name if company else "OFC360 Organization")
    safe_ctx.setdefault("billing_portal_url", f"{settings.FRONTEND_BASE_URL.rstrip('/')}/organization/billing")
    safe_ctx.setdefault("support_email", settings.BILLING_SUPPLIER_EMAIL)

    subject = str(safe_ctx.get("subject") or default_subject)[:255]
    html_body = _render_template(template_file, safe_ctx)

    log_row = existing
    if log_row is None:
        log_row = BillingNotificationLog(
            company_id=company_id,
            event_type=event_type,
            recipient_email=email,
            dedupe_key=dedupe_key,
            subject=subject,
            status="PENDING",
            attempt_count=0,
            metadata_json={"template": template_file},
        )
        session.add(log_row)
        await session.flush()

    log_row.attempt_count = int(log_row.attempt_count or 0) + 1
    try:
        res = await dispatch_send_email(email, subject, html_body)
        log_row.status = "QUEUED" if res.get("status") == "queued" else "SENT"
        log_row.sent_at = datetime.now(timezone.utc)
        log_row.last_error = None
    except Exception as exc:
        log_row.status = "FAILED"
        log_row.last_error = str(exc)[:500]
        logger.warning("Billing email %s failed for company=%s: %s", event_type, company_id, type(exc).__name__)
    await session.flush()
    return log_row
