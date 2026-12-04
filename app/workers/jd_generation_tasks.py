"""Dedicated Celery queue for slow AI JD inference."""

from __future__ import annotations

import asyncio

from app.workers.celery_app import celery_app

_loop: asyncio.AbstractEventLoop | None = None


if celery_app is not None:
    @celery_app.task(name="app.workers.jd_generation_tasks.generate_jd_task", max_retries=0, soft_time_limit=900, time_limit=930)
    def generate_jd_task(job_id: str) -> None:
        global _loop
        from app.services.jd_generation_jobs import run_jd_job

        if _loop is None or _loop.is_closed():
            _loop = asyncio.new_event_loop()
        _loop.run_until_complete(run_jd_job(job_id))
