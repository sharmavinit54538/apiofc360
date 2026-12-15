"""Hourly cleanup of expired private interview recordings."""
import asyncio

from app.db.database import AsyncSessionLocal, engine
from app.services.interview_media import expire_recordings
from app.workers.celery_app import celery_app


@celery_app.task(name="app.workers.interview_tasks.expire_recordings")
def expire_recordings_task() -> int:
    async def run():
        try:
            async with AsyncSessionLocal() as db:
                return await expire_recordings(db, apply=True)
        finally:
            await engine.dispose()

    return asyncio.run(run())
