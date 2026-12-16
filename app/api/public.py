"""Public contact, customer feedback, and testimonials API routes (no authentication)."""

from __future__ import annotations

import html
import logging
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.rate_limiter import (
    check_public_contact_rate_limit,
    check_public_feedback_rate_limit,
)
from app.db.base import tenant_id_ctx
from app.db.database import get_db_session
from app.models.public_engagement import ContactLead, Feedback
from app.schemas.public_engagement import (
    ContactCreateRequest,
    FeedbackCreateRequest,
    PublicSubmissionResponse,
    PublicTestimonialItem,
    PublicTestimonialsResponse,
)
from app.workers.notification_tasks import dispatch_send_email

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/public", tags=["Public Engagement"])


async def _send_contact_lead_notification(
    *,
    lead_id: str,
    recipients: list[str],
    name: str,
    email: str,
    company: str | None,
    team_size: str | None,
    message: str,
) -> None:
    """Deliver contact lead notification email in the background without failing requests or logging PII."""
    safe_name = html.escape(name)
    safe_email = html.escape(email)
    safe_company = html.escape(company or "—")
    safe_team_size = html.escape(team_size or "—")
    safe_message = html.escape(message).replace("\n", "<br>")

    html_body = (
        "<html><body>"
        "<h2>New Contact Lead</h2>"
        f"<p><strong>Lead ID:</strong> {html.escape(lead_id)}</p>"
        f"<p><strong>Name:</strong> {safe_name}</p>"
        f"<p><strong>Email:</strong> {safe_email}</p>"
        f"<p><strong>Company:</strong> {safe_company}</p>"
        f"<p><strong>Team Size:</strong> {safe_team_size}</p>"
        f"<p><strong>Message:</strong><br>{safe_message}</p>"
        "</body></html>"
    )
    subject = "New OFC360 Contact Lead"

    for recipient in recipients:
        try:
            await dispatch_send_email(
                to_email=recipient,
                subject=subject,
                html_body=html_body,
                suppress_dev_body_log=True,
            )
        except Exception as exc:
            logger.warning(
                "Contact lead notification email failed | lead_id=%s | error=%s",
                lead_id,
                type(exc).__name__,
            )


@router.post(
    "/contact",
    status_code=status.HTTP_201_CREATED,
    response_model=PublicSubmissionResponse,
    dependencies=[Depends(check_public_contact_rate_limit)],
    summary="Submit a public contact inquiry",
)
async def submit_public_contact(
    payload: ContactCreateRequest,
    background_tasks: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> PublicSubmissionResponse:
    """Store an inbound contact inquiry unless honeypot is populated."""
    if payload.website_url is not None:
        return PublicSubmissionResponse(success=True, id=None)

    tenant_id_ctx.set(None)
    lead = ContactLead(
        name=payload.name,
        email=str(payload.email),
        company=payload.company,
        team_size=payload.team_size,
        message=payload.message,
        status="new",
    )
    db.add(lead)
    await db.commit()
    await db.refresh(lead)

    notify_raw = (getattr(settings, "CONTACT_NOTIFY_EMAIL", "") or "").strip()
    if notify_raw:
        recipients = [addr.strip() for addr in notify_raw.split(",") if addr.strip()]
        if recipients:
            background_tasks.add_task(
                _send_contact_lead_notification,
                lead_id=str(lead.id),
                recipients=recipients,
                name=lead.name,
                email=lead.email,
                company=lead.company,
                team_size=lead.team_size,
                message=lead.message,
            )

    return PublicSubmissionResponse(success=True, id=str(lead.id))


@router.post(
    "/feedback",
    status_code=status.HTTP_201_CREATED,
    response_model=PublicSubmissionResponse,
    dependencies=[Depends(check_public_feedback_rate_limit)],
    summary="Submit public customer feedback",
)
async def submit_public_feedback(
    payload: FeedbackCreateRequest,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> PublicSubmissionResponse:
    """Store website customer feedback unless honeypot is populated."""
    if payload.website_url is not None:
        return PublicSubmissionResponse(success=True, id=None)

    tenant_id_ctx.set(None)
    item = Feedback(
        name=payload.name,
        email=str(payload.email),
        company=payload.company,
        rating=payload.rating,
        message=payload.message,
        publish_consent=payload.publish_consent,
        source=payload.source,
        status="new",
    )
    db.add(item)
    await db.commit()
    await db.refresh(item)

    return PublicSubmissionResponse(success=True, id=str(item.id))


@router.get(
    "/testimonials",
    status_code=status.HTTP_200_OK,
    response_model=PublicTestimonialsResponse,
    summary="List newest public testimonials with publish consent",
)
async def list_public_testimonials(
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> PublicTestimonialsResponse:
    """Return newest 12 non-rejected feedback entries with explicit publish consent (never exposing email)."""
    tenant_id_ctx.set(None)
    stmt = (
        select(Feedback)
        .where(
            Feedback.publish_consent.is_(True),
            Feedback.status.in_(("new", "approved")),
        )
        .order_by(Feedback.created_at.desc(), Feedback.id.desc())
        .limit(12)
    )
    rows = (await db.execute(stmt)).scalars().all()
    return PublicTestimonialsResponse(
        items=[
            PublicTestimonialItem(
                id=str(row.id),
                name=row.name,
                company=row.company,
                rating=row.rating,
                message=row.message,
            )
            for row in rows
        ]
    )
