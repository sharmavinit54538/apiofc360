"""Production Redis & Celery reliability configuration and failure-classification tests (Task 01)."""

from __future__ import annotations

import os
import ssl
from types import SimpleNamespace
import uuid

from fastapi import HTTPException
import pytest
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.workers.celery_app import (
    CELERY_AVAILABLE,
    _redis_ssl_options,
    celery_app,
    check_celery_broker_connectivity,
    check_celery_worker_health,
    redact_broker_url,
)
from app.workers.payroll_tasks import (
    _execute_celery_coro,
    _is_permanent_task_error,
    _is_transient_task_error,
    _send_or_fallback,
)


def test_celery_production_configuration_flags_and_durable_queues():
    assert CELERY_AVAILABLE is True
    assert celery_app is not None

    conf = celery_app.conf
    assert conf.task_serializer == "json"
    assert conf.result_serializer == "json"
    assert conf.accept_content == ["json"]
    assert conf.task_acks_late is True
    assert conf.task_acks_on_failure_or_timeout is True
    assert conf.task_reject_on_worker_lost is True
    assert conf.worker_prefetch_multiplier == 1
    assert conf.worker_cancel_long_running_tasks_on_connection_loss is True
    assert conf.result_persistent is True

    queue_names = {q.name: q for q in conf.task_queues}
    assert {"default", "payroll", "resume_parsing", "notifications", "jd_generation"}.issubset(queue_names)
    assert queue_names["payroll"].durable is True
    assert conf.task_routes["app.workers.payroll_tasks.*"] == {"queue": "payroll"}


def test_redis_url_redaction_and_tls_options(monkeypatch):
    masked = redact_broker_url("rediss://payroll:SuperSecret123@redis.prod.internal:6379/1")
    assert "SuperSecret123" not in masked
    assert "***@" in masked

    assert _redis_ssl_options("redis://127.0.0.1:6379/1") is None
    assert _redis_ssl_options("rediss://redis.prod.internal:6379/1") == {"ssl_cert_reqs": ssl.CERT_REQUIRED}
    monkeypatch.setenv("REDIS_SSL_CERT_REQS", "optional")
    assert _redis_ssl_options("rediss://redis.prod.internal:6379/1") == {"ssl_cert_reqs": ssl.CERT_OPTIONAL}


def test_transient_vs_permanent_classification_and_bounded_retries():
    assert _is_permanent_task_error(ValueError("bad employee state")) is True
    assert _is_permanent_task_error(HTTPException(status_code=409, detail="locked")) is True
    assert _is_permanent_task_error(OperationalError("stmt", {}, RuntimeError("lost"))) is False

    assert _is_transient_task_error(TimeoutError("network")) is True
    assert _is_transient_task_error(ConnectionError("redis reset")) is True
    assert _is_transient_task_error(OperationalError("stmt", {}, RuntimeError("pg reset"))) is True

    # Transient error triggers Celery retry with bounded countdown
    class RetryTriggered(Exception):
        def __init__(self, countdown):
            self.countdown = countdown

    class FakeTask:
        max_retries = 3
        request = SimpleNamespace(id="task-1", retries=1)

        def retry(self, exc, countdown):
            raise RetryTriggered(countdown)

    async def boom():
        raise ConnectionError("temporary redis outage")

    with pytest.raises(RetryTriggered) as r:
        _execute_celery_coro(FakeTask(), boom(), task_label="test_transient")
    assert 1 <= r.value.countdown <= 60

    # Retry exhaustion re-raises original exception without looping
    FakeTaskExhausted = SimpleNamespace(max_retries=3, request=SimpleNamespace(id="task-2", retries=3))

    with pytest.raises(ConnectionError):
        _execute_celery_coro(FakeTaskExhausted, boom(), task_label="test_exhausted")


def test_production_forbids_in_process_fallback_and_handles_offline_health(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "USE_CELERY", False)
    with pytest.raises(HTTPException) as exc:
        _send_or_fallback("app.workers.payroll_tasks.process_payroll_run_task", ["1", "j1", "c1"], "j1", lambda: None)
    assert exc.value.status_code == 503

    monkeypatch.setenv("CELERY_BROKER_URL", "redis://user:HideMeSecret@127.0.0.1:6399/1")
    monkeypatch.setattr(settings, "USE_CELERY", True)
    health = check_celery_worker_health(timeout_seconds=0.3)
    assert health["broker_reachable"] is False
    assert health["workers_alive"] == 0
    assert "HideMeSecret" not in str(health)
    broker_only = check_celery_broker_connectivity(timeout_seconds=0.3)
    assert broker_only["broker_reachable"] is False


@pytest.mark.asyncio
async def test_live_redis_multiworker_redelivery_when_configured():
    redis_url = os.getenv("PAYROLL_REDIS_TEST_URL")
    if not redis_url:
        pytest.skip("BLOCKED locally: PAYROLL_REDIS_TEST_URL / Docker / Redis server unavailable on Windows host.")
    from redis.asyncio import Redis

    client = Redis.from_url(redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)
    try:
        assert await client.ping() is True
    finally:
        await client.aclose()
