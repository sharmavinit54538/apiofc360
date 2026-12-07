"""Celery Beat and startup recovery worker for scheduled and expired announcements."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.db.database import AsyncSessionLocal, engine
from app.services.communication_service import CommunicationService
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


async def process_due_announcements_once(session_factory: Any = AsyncSessionLocal) -> dict[str, int]:
    """Process due scheduled publications and elapsed expirations across all active companies."""
    from app.services.scheduled_job_guard import guarded_poll
    async def execute():
        async with session_factory() as db:
            return await CommunicationService.process_due_scheduled_and_expired_for_session(db)
    return await guarded_poll(session_factory, 'announcement_recovery', execute, {'published': 0, 'expired': 0})


if celery_app is not None:

    @celery_app.task(
        name="app.workers.announcement_tasks.process_scheduled_announcements",
        acks_late=True,
    )
    def process_scheduled_announcements_task() -> dict[str, int]:
        """Publish due scheduled announcements and expire overdue announcements."""

        async def _run() -> dict[str, int]:
            try:
                return await process_due_announcements_once()
            finally:
                await engine.dispose()

        return asyncio.run(_run())
