"""Dedicated Celery queue for slow AI JD inference."""

from __future__ import annotations

import asyncio

from app.workers.celery_app import celery_app

_loop: asyncio.AbstractEventLoop | None = None


if celery_app is not None:
    @celery_app.task(name="app.workers.jd_generation_tasks.generate_jd_task", max_retries=0, soft_time_limit=60, time_limit=75)
    def generate_jd_task(job_id: str) -> None:
        global _loop
        from app.services.jd_generation_jobs import _fail_job, run_jd_job

        if _loop is None or _loop.is_closed():
            _loop = asyncio.new_event_loop()
        try:
            _loop.run_until_complete(run_jd_job(job_id))
        except Exception as exc:
            is_soft_timeout = "SoftTimeLimitExceeded" in type(exc).__name__
            try:
                _loop.run_until_complete(
                    _fail_job(
                        job_id,
                        code="AI_GENERATION_TIMEOUT" if is_soft_timeout else "AI_GENERATION_FAILED",
                        message=(
                            "AI job description generation timed out. Please retry or use the manual JD template."
                            if is_soft_timeout
                            else "AI generation failed unexpectedly. Please retry or use the manual JD template."
                        ),
                    )
                )
            except Exception:
                pass
            if not is_soft_timeout:
                raise
