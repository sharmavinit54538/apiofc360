"""Celery and asyncio background tasks for Roster notification outbox & shift reminders (R38)."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import and_, select

from app.db.base import tenant_id_ctx
from app.db.database import AsyncSessionLocal, engine
from app.models.employee import Employee
from app.models.shift_plan import ShiftPlanEntry
from app.services.scheduled_job_guard import guarded_poll

logger = logging.getLogger(__name__)


async def drain_roster_notification_outbox(
    batch_size: int = 100,
    company_id: Optional[uuid.UUID] = None,
) -> dict[str, Any]:
    """Drain due RosterNotificationOutbox rows under advisory overlap lock."""
    from app.attendance.services.roster_compliance_service import drain_roster_outbox

    async def _execute() -> dict[str, Any]:
        scope = tenant_id_ctx.set(company_id)
        try:
            async with AsyncSessionLocal() as db, db.begin():
                return await drain_roster_outbox(db, batch_size=batch_size, company_id=company_id)
        finally:
            tenant_id_ctx.reset(scope)

    return await guarded_poll(
        AsyncSessionLocal,
        "roster_outbox_drain",
        _execute,
        {"claimed": 0, "sent": 0, "skipped": 1, "failed": 0, "lock_skipped": True},
    )


async def dispatch_upcoming_shift_reminders(
    window_hours: int = 12,
    batch_size: int = 500,
) -> dict[str, Any]:
    """Enqueue idempotent upcoming shift reminder notifications within strict tenant boundaries."""
    from app.attendance.services.roster_compliance_service import (
        drain_roster_outbox,
        enqueue_roster_notification,
    )

    now = datetime.now(timezone.utc)
    horizon = now + timedelta(hours=max(1, min(int(window_hours), 48)))

    async def _execute() -> dict[str, Any]:
        root_ctx = tenant_id_ctx.set(None)
        queued = 0
        companies_seen: set[uuid.UUID] = set()
        try:
            async with AsyncSessionLocal() as db, db.begin():
                stmt = (
                    select(ShiftPlanEntry, Employee)
                    .join(Employee, ShiftPlanEntry.employee_id == Employee.id)
                    .where(
                        and_(
                            ShiftPlanEntry.is_published_active.is_(True),
                            ShiftPlanEntry.cancelled_at.is_(None),
                            ShiftPlanEntry.is_weekly_off.is_(False),
                            ShiftPlanEntry.is_holiday.is_(False),
                            ShiftPlanEntry.effective_start_utc.is_not(None),
                            ShiftPlanEntry.effective_start_utc >= now,
                            ShiftPlanEntry.effective_start_utc <= horizon,
                            Employee.company_id == ShiftPlanEntry.company_id,
                            Employee.user_id.is_not(None),
                            Employee.is_active.is_(True),
                            Employee.is_deleted.is_(False),
                        )
                    )
                    .order_by(ShiftPlanEntry.effective_start_utc.asc())
                    .limit(batch_size)
                )
                rows = (await db.execute(stmt)).all()
                for entry, emp in rows:
                    companies_seen.add(entry.company_id)
                    scope = tenant_id_ctx.set(entry.company_id)
                    try:
                        start_utc_iso = (
                            entry.effective_start_utc.isoformat()
                            if entry.effective_start_utc
                            else entry.shift_date.isoformat()
                        )
                        dedupe_key = f"shift-reminder:{entry.company_id}:{entry.id}:{start_utc_iso}"
                        res_id = await enqueue_roster_notification(
                            db,
                            company_id=entry.company_id,
                            event_type="UPCOMING_SHIFT_REMINDER",
                            dedupe_key=dedupe_key,
                            recipient_user_ids=[emp.user_id],
                            title=f"Upcoming shift reminder: {entry.shift_name or 'Scheduled Shift'}",
                            body=(
                                f"Your {entry.shift_name or 'scheduled'} shift on "
                                f"{entry.shift_date.isoformat()} starts soon."
                            ),
                            link="/rosters",
                            entity_type="shift_plan_entry",
                            entity_id=str(entry.id),
                            metadata={
                                "shift_date": entry.shift_date.isoformat(),
                                "shift_name": entry.shift_name,
                                "effective_start_utc": start_utc_iso,
                            },
                        )
                        if res_id is not None:
                            queued += 1
                    finally:
                        tenant_id_ctx.reset(scope)

                drain_stats = await drain_roster_outbox(db, batch_size=batch_size)
            return {
                "companies": len(companies_seen),
                "queued": queued,
                "outbox": drain_stats,
            }
        finally:
            tenant_id_ctx.reset(root_ctx)

    return await guarded_poll(
        AsyncSessionLocal,
        "roster_shift_reminders",
        _execute,
        {"companies": 0, "queued": 0, "lock_skipped": True},
    )


try:
    from app.workers.celery_app import CELERY_AVAILABLE, celery_app

    if CELERY_AVAILABLE and celery_app is not None:

        @celery_app.task(
            bind=True,
            name="app.workers.roster_tasks.drain_outbox",
            max_retries=3,
            default_retry_delay=15,
            acks_late=True,
        )
        def drain_roster_notification_outbox_task(
            self,
            batch_size: int = 100,
            company_id: Optional[str] = None,
        ) -> dict[str, Any]:
            cid = uuid.UUID(company_id) if company_id else None

            async def _run() -> dict[str, Any]:
                try:
                    return await drain_roster_notification_outbox(batch_size=batch_size, company_id=cid)
                finally:
                    await engine.dispose()

            try:
                return asyncio.run(_run())
            except Exception as exc:
                logger.exception("Roster outbox drain task failed: %s", exc)
                raise self.retry(exc=exc, countdown=min(120, (2 ** self.request.retries) * 10))

        @celery_app.task(
            bind=True,
            name="app.workers.roster_tasks.dispatch_shift_reminders",
            max_retries=2,
            default_retry_delay=60,
            acks_late=True,
        )
        def dispatch_upcoming_shift_reminders_task(
            self,
            window_hours: int = 12,
            batch_size: int = 500,
        ) -> dict[str, Any]:
            async def _run() -> dict[str, Any]:
                try:
                    return await dispatch_upcoming_shift_reminders(
                        window_hours=window_hours, batch_size=batch_size
                    )
                finally:
                    await engine.dispose()

            try:
                return asyncio.run(_run())
            except Exception as exc:
                logger.exception("Roster shift reminder task failed: %s", exc)
                raise self.retry(exc=exc, countdown=min(180, (2 ** self.request.retries) * 15))
except ImportError:
    pass
