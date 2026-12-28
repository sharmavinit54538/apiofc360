"""Terminal-state guarantees for asynchronous JD generation."""

import time
import uuid
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import jd_generation_jobs as jobs
from app.services import jd_generator_service as generator_module


@pytest.fixture
def job_store(monkeypatch):
    job_id = str(uuid.uuid4())
    job = {
        "job_id": job_id,
        "owner": "user-1",
        "company": "company-1",
        "state": "QUEUED",
        "created_at": time.time(),
        "payload": {"job_title": "Developer", "employment_type": "Full-time"},
        "company_context": {},
        "active_key": "active-key",
        "result": None,
        "error": None,
    }
    store = {job_id: job}

    async def load(key):
        return store.get(key, {}).copy() or None

    async def save(value):
        store[value["job_id"]] = value.copy()

    monkeypatch.setattr(jobs, "_load", load)
    monkeypatch.setattr(jobs, "_save", save)
    monkeypatch.setattr(jobs, "_release_active", AsyncMock())
    monkeypatch.setattr(jobs, "get_redis_client", lambda: SimpleNamespace(connect=AsyncMock()))
    return store, job_id


@pytest.mark.asyncio
async def test_worker_error_persists_failed_status(job_store, monkeypatch, caplog):
    store, job_id = job_store
    generate = AsyncMock(side_effect=RuntimeError("provider broke"))
    monkeypatch.setattr(generator_module, "get_jd_generator_service", lambda: SimpleNamespace(generate_structured_jd=generate))

    await jobs.run_jd_job(job_id)

    assert store[job_id]["state"] == "FAILED"
    assert store[job_id]["error"]["code"] == "AI_GENERATION_FAILED"
    assert store[job_id]["payload"] is None
    assert "provider broke" in caplog.text


@pytest.mark.asyncio
async def test_unconsumed_job_expires_on_poll(job_store):
    store, job_id = job_store
    store[job_id]["created_at"] -= jobs._QUEUE_TIMEOUT_SECONDS + 1

    status = await jobs.get_owned_jd_job(job_id, {"sub": "user-1", "company_id": "company-1"})

    assert status["status"] == "FAILED"
    assert status["error"]["code"] == "AI_QUEUE_TIMEOUT"
    assert store[job_id]["state"] == "FAILED"


@pytest.mark.asyncio
async def test_hung_generation_is_bounded(job_store, monkeypatch):
    store, job_id = job_store

    async def hang(*args, **kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr(generator_module, "get_jd_generator_service", lambda: SimpleNamespace(generate_structured_jd=hang))
    monkeypatch.setattr(jobs.settings, "AI_JD_JOB_TIMEOUT_SECONDS", 0.01)

    await jobs.run_jd_job(job_id)

    assert store[job_id]["state"] == "FAILED"
    assert store[job_id]["error"]["code"] == "AI_GENERATION_TIMEOUT"
    assert store[job_id]["payload"] is None


@pytest.mark.asyncio
async def test_abandoned_running_job_expires_on_poll(job_store):
    store, job_id = job_store
    store[job_id].update(state="GENERATING", started_at=time.time() - float(jobs.settings.AI_JD_JOB_TIMEOUT_SECONDS) - jobs._WORKER_GRACE_SECONDS - 1)

    status = await jobs.get_owned_jd_job(job_id, {"sub": "user-1", "company_id": "company-1"})

    assert status["status"] == "FAILED"
    assert status["error"]["code"] == "AI_GENERATION_TIMEOUT"


def test_celery_soft_time_limit_marks_job_failed(monkeypatch):
    from app.workers import jd_generation_tasks as task_mod

    class SoftTimeLimitExceeded(Exception):
        pass

    failed_calls = []

    async def boom(_job_id):
        raise SoftTimeLimitExceeded("soft limit hit")

    async def fake_fail(job_id, *, code, message):
        failed_calls.append((job_id, code, message))

    monkeypatch.setattr(jobs, "run_jd_job", boom)
    monkeypatch.setattr(jobs, "_fail_job", fake_fail)

    if task_mod.celery_app is not None:
        task_mod.generate_jd_task("job-soft-limit")
        assert len(failed_calls) == 1
        assert failed_calls[0][0] == "job-soft-limit"
        assert failed_calls[0][1] == "AI_GENERATION_TIMEOUT"
