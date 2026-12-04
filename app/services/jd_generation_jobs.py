"""Tenant-owned JD generation jobs backed by the existing Redis and Celery stack."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from typing import Any

from app.core.config import settings
from app.core.exceptions import AppException
from app.core.redis_client import get_redis_client
from app.schemas.recruitment import JobDescriptionStructuredRequest

logger = logging.getLogger(__name__)
_JOB_TTL_SECONDS = 3600
_ACTIVE_TTL_SECONDS = 900
_local_lock = asyncio.Lock()
_local_tasks: dict[str, asyncio.Task] = {}


def _job_key(job_id: str) -> str:
    return f"ai_jd:job:{job_id}"


def _active_key(owner: str, company: str, payload: JobDescriptionStructuredRequest) -> str:
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    return f"ai_jd:active:{company}:{owner}:{digest}"


async def _load(job_id: str) -> dict[str, Any] | None:
    raw = await get_redis_client().get(_job_key(job_id))
    return json.loads(raw) if raw else None


async def _save(job: dict[str, Any]) -> None:
    await get_redis_client().set(_job_key(job["job_id"]), json.dumps(job), ttl_seconds=_JOB_TTL_SECONDS)


async def _release_active(job: dict[str, Any]) -> None:
    redis = get_redis_client()
    key = job["active_key"]
    if redis._connected and redis._redis:
        await redis._redis.eval(
            "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0",
            1, key, job["job_id"],
        )
    elif await redis.get(key) == job["job_id"]:
        await redis.delete(key)


async def submit_jd_job(
    payload: JobDescriptionStructuredRequest,
    company_context: dict[str, Any] | None,
    claims: dict[str, Any],
) -> dict[str, str]:
    """Accept a bounded job quickly; only an isolated worker performs inference."""
    owner = str(claims.get("sub") or "")
    company = str(claims.get("company_id") or "")
    if not owner or not company:
        raise AppException(message="Recruitment access is required.", code="FORBIDDEN", status_code=403)

    redis = get_redis_client()
    connected = await redis.connect()
    if not connected and settings.ENVIRONMENT.lower() in {"production", "prod", "staging"}:
        raise AppException(message="JD generation queue is unavailable.", code="AI_QUEUE_UNAVAILABLE", status_code=503)

    active_key = _active_key(owner, company, payload)
    async with _local_lock:
        existing_id = await redis.get(active_key)
        if existing_id:
            existing = await _load(existing_id)
            if existing and existing["state"] in {"QUEUED", "GENERATING", "VALIDATING"}:
                return {"job_id": existing_id, "status": existing["state"]}
            await _release_active(existing or {"active_key": active_key, "job_id": existing_id})

        job_id = str(uuid.uuid4())
        if connected and redis._redis:
            claimed = await redis._redis.set(active_key, job_id, nx=True, ex=_ACTIVE_TTL_SECONDS)
            if not claimed:
                existing_id = await redis.get(active_key)
                existing = await _load(existing_id) if existing_id else None
                if existing:
                    return {"job_id": existing_id, "status": existing["state"]}
                raise AppException(message="JD generation is already starting. Please retry shortly.", code="AI_JOB_DUPLICATE", status_code=409)
        else:
            await redis.set(active_key, job_id, ttl_seconds=_ACTIVE_TTL_SECONDS)

        job = {
            "job_id": job_id,
            "owner": owner,
            "company": company,
            "state": "QUEUED",
            "created_at": time.time(),
            "payload": payload.model_dump(mode="json"),
            "company_context": company_context,
            "active_key": active_key,
            "result": None,
            "error": None,
        }
        await _save(job)

        try:
            if settings.USE_CELERY:
                from app.workers.celery_app import celery_app
                if celery_app is None:
                    raise RuntimeError("Celery is unavailable")
                celery_app.send_task("app.workers.jd_generation_tasks.generate_jd_task", args=[job_id], queue="jd_generation", task_id=job_id)
            elif settings.ENVIRONMENT.lower() in {"production", "prod", "staging"}:
                raise RuntimeError("Celery must be enabled for durable JD generation")
            else:
                task = asyncio.create_task(run_jd_job(job_id), name=f"ai-jd-{job_id}")
                _local_tasks[job_id] = task
                task.add_done_callback(lambda _task, key=job_id: _local_tasks.pop(key, None))
        except Exception as exc:
            await redis.delete(_job_key(job_id))
            await redis.delete(active_key)
            logger.warning("ai_jd_job stage=dispatch status=failed error_type=%s", type(exc).__name__)
            raise AppException(message="JD generation queue is unavailable. Please retry shortly.", code="AI_QUEUE_UNAVAILABLE", status_code=503) from exc

    return {"job_id": job_id, "status": "QUEUED"}


async def run_jd_job(job_id: str) -> None:
    redis = get_redis_client()
    await redis.connect()
    job = await _load(job_id)
    if not job or job["state"] == "CANCELLED":
        return
    job["state"] = "GENERATING"
    await _save(job)
    started = time.perf_counter()
    try:
        from app.services.jd_generator_service import get_jd_generator_service, set_background_jd, reset_background_jd
        request = JobDescriptionStructuredRequest.model_validate(job["payload"])
        budget_token = set_background_jd(True)
        try:
            result = await get_jd_generator_service().generate_structured_jd(request, job["company_context"])
        finally:
            reset_background_jd(budget_token)
        latest = await _load(job_id)
        if not latest or latest["state"] == "CANCELLED":
            return
        latest["state"] = "VALIDATING"
        await _save(latest)
        response = result.model_dump(mode="json")
        latest = await _load(job_id)
        if not latest or latest["state"] == "CANCELLED":
            return
        latest["result"] = response
        latest["state"] = "COMPLETED"
        latest["payload"] = None
        latest["company_context"] = None
        await _save(latest)
        logger.info("ai_jd_job stage=complete duration_ms=%.1f", (time.perf_counter() - started) * 1000)
    except asyncio.CancelledError:
        latest = await _load(job_id)
        if latest and latest["state"] != "CANCELLED":
            latest["state"] = "CANCELLED"
            await _save(latest)
        raise
    except Exception as exc:
        logger.exception(
            "ai_jd_job stage=failed error_type=%s error_code=%s duration_ms=%.1f",
            type(exc).__name__, getattr(exc, "code", "AI_GENERATION_FAILED"),
            (time.perf_counter() - started) * 1000,
        )
        latest = await _load(job_id)
        if latest and latest["state"] != "CANCELLED":
            latest["state"] = "FAILED"
            latest["error"] = {
                "code": getattr(exc, "code", "AI_GENERATION_FAILED"),
                "message": str(exc) if isinstance(exc, AppException) else "AI generation failed. Please retry or use the manual JD template.",
            }
            latest["payload"] = None
            latest["company_context"] = None
            await _save(latest)
    finally:
        latest = await _load(job_id)
        if latest:
            await _release_active(latest)


async def get_owned_jd_job(job_id: str, claims: dict[str, Any]) -> dict[str, Any]:
    try:
        uuid.UUID(job_id)
    except ValueError as exc:
        raise AppException(message="JD generation job was not found.", code="NOT_FOUND", status_code=404) from exc
    job = await _load(job_id)
    if not job or job["company"] != str(claims.get("company_id")) or job["owner"] != str(claims.get("sub")):
        raise AppException(message="JD generation job was not found.", code="NOT_FOUND", status_code=404)
    return {"job_id": job_id, "status": job["state"], "result": job["result"] if job["state"] == "COMPLETED" else None, "error": job["error"] if job["state"] == "FAILED" else None}


async def cancel_owned_jd_job(job_id: str, claims: dict[str, Any]) -> dict[str, Any]:
    await get_owned_jd_job(job_id, claims)
    job = await _load(job_id)
    if job and job["state"] in {"QUEUED", "GENERATING", "VALIDATING"}:
        job["state"] = "CANCELLED"
        job["payload"] = None
        job["company_context"] = None
        await _save(job)
        await _release_active(job)
        task = _local_tasks.get(job_id)
        if task:
            task.cancel()
        elif settings.USE_CELERY:
            from app.workers.celery_app import celery_app
            if celery_app:
                celery_app.control.revoke(job_id, terminate=False)
    return {"job_id": job_id, "status": job["state"] if job else "CANCELLED"}
