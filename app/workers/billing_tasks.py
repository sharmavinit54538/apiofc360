"""Celery background tasks for billing webhooks, reconciliation, and subscription lifecycle."""

from __future__ import annotations

import asyncio
import logging
import uuid

from app.core.config import settings
from app.db.database import AsyncSessionLocal

logger = logging.getLogger(__name__)


async def _run_process_webhook(event_id: str) -> str:
    from app.services.billing_webhook_service import process_webhook_event

    async with AsyncSessionLocal() as session:
        ev = await process_webhook_event(session, uuid.UUID(event_id))
        return ev.status


async def _run_retry_webhooks() -> int:
    from app.services.billing_reconciliation_service import retry_due_webhook_events

    async with AsyncSessionLocal() as session:
        return await retry_due_webhook_events(session)


async def _run_reconcile() -> dict:
    from app.services.billing_reconciliation_service import run_payment_reconciliation

    async with AsyncSessionLocal() as session:
        run = await run_payment_reconciliation(session, trigger_source="scheduled")
        return run.summary_json or {"status": run.status}


async def _run_lifecycle() -> dict:
    from app.services.billing_reconciliation_service import process_subscription_expirations_and_reminders

    async with AsyncSessionLocal() as session:
        return await process_subscription_expirations_and_reminders(session)


try:
    from app.workers.celery_app import CELERY_AVAILABLE, celery_app

    if CELERY_AVAILABLE and celery_app is not None:

        @celery_app.task(
            bind=True,
            name="app.workers.billing_tasks.process_billing_webhook_event",
            max_retries=5,
            default_retry_delay=30,
            acks_late=True,
        )
        def process_billing_webhook_event_task(self, event_id: str):
            status_val = asyncio.run(_run_process_webhook(event_id))
            return {"event_id": event_id, "status": status_val}

        @celery_app.task(
            name="app.workers.billing_tasks.retry_billing_webhooks",
            acks_late=True,
        )
        def retry_billing_webhooks_task():
            count = asyncio.run(_run_retry_webhooks())
            return {"retried": count}

        @celery_app.task(
            name="app.workers.billing_tasks.reconcile_razorpay_payments",
            acks_late=True,
        )
        def reconcile_razorpay_payments_task():
            return asyncio.run(_run_reconcile())

        @celery_app.task(
            name="app.workers.billing_tasks.process_subscription_lifecycle",
            acks_late=True,
        )
        def process_subscription_lifecycle_task():
            return asyncio.run(_run_lifecycle())

except ImportError:
    pass


async def dispatch_billing_webhook_processing(event_id: uuid.UUID) -> None:
    """Queue webhook event via Celery or process inline cleanly when Celery is disabled."""
    if settings.USE_CELERY:
        try:
            from app.workers.billing_tasks import process_billing_webhook_event_task

            process_billing_webhook_event_task.delay(str(event_id))
            return
        except Exception as exc:
            logger.warning("Celery webhook enqueue failed (%s); processing inline.", type(exc).__name__)
    await _run_process_webhook(str(event_id))
