"""JD queue ownership, deduplication, completion, and cancellation regressions."""

import asyncio
import time
import uuid
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.core.exceptions import AppException
from app.core.redis_client import get_redis_client
from app.schemas.recruitment import JobDescriptionStructuredRequest, JobDescriptionStructuredResponse
from app.services.jd_generation_jobs import cancel_owned_jd_job, get_owned_jd_job, submit_jd_job


@pytest.fixture
def local_queue(monkeypatch):
    monkeypatch.setattr(settings, "USE_CELERY", False)
    monkeypatch.setattr(settings, "ENVIRONMENT", "local")
    monkeypatch.setattr(get_redis_client(), "connect", AsyncMock(return_value=False))


@pytest.mark.asyncio
async def test_jd_job_completes_without_blocking_submission_or_leaking_tenants(local_queue, monkeypatch):
    class Generator:
        async def generate_structured_jd(self, request, company_context):
            await asyncio.sleep(0.02)
            return JobDescriptionStructuredResponse(
                title=request.job_title, summary="A valid job overview for this role and team.",
                location=request.location, work_mode=request.work_mode,
                employment_type=request.employment_type, department=request.department,
            )

    monkeypatch.setattr("app.services.jd_generator_service.get_jd_generator_service", lambda: Generator())
    owner = {"sub": str(uuid.uuid4()), "company_id": str(uuid.uuid4())}
    request = JobDescriptionStructuredRequest(job_title="Accountant")
    started = time.perf_counter()
    accepted = await submit_jd_job(request, None, owner)
    assert time.perf_counter() - started < 1
    for _ in range(50):
        status = await get_owned_jd_job(accepted["job_id"], owner)
        if status["status"] == "COMPLETED":
            break
        await asyncio.sleep(0.01)
    assert status["status"] == "COMPLETED"
    assert status["result"]["title"] == "Accountant"
    with pytest.raises(AppException) as exc:
        await get_owned_jd_job(accepted["job_id"], {**owner, "company_id": str(uuid.uuid4())})
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_duplicate_submission_and_owner_cancellation(local_queue, monkeypatch):
    blocker = asyncio.Event()

    class Generator:
        async def generate_structured_jd(self, request, company_context):
            await blocker.wait()
            raise AssertionError("Cancelled generation should not complete")

    monkeypatch.setattr("app.services.jd_generator_service.get_jd_generator_service", lambda: Generator())
    owner = {"sub": str(uuid.uuid4()), "company_id": str(uuid.uuid4())}
    request = JobDescriptionStructuredRequest(job_title="Frontend Developer")
    first = await submit_jd_job(request, None, owner)
    second = await submit_jd_job(request, None, owner)
    assert first["job_id"] == second["job_id"]
    with pytest.raises(AppException):
        await cancel_owned_jd_job(first["job_id"], {**owner, "sub": str(uuid.uuid4())})
    cancelled = await cancel_owned_jd_job(first["job_id"], owner)
    assert cancelled["status"] == "CANCELLED"
    blocker.set()
    await asyncio.sleep(0)
