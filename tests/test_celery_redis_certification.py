"""Real Celery + Redis integration certification suite.

Runs strictly against an isolated test database (`ofc360_remediation_test`)
and local Redis (`localhost:6379`) with USE_CELERY=true. Never touches
equnixsphere_prod.

Environment note:
- On Redis >= 6.0 (e.g. Docker `redis:7-alpine`), all tests including live
  Celery worker task consumption, queue routing, worker restart recovery, and
  Beat broker dispatch execute end-to-end.
- On older Windows Redis ports (< 6.0, e.g. 3.0.504) paired with `kombu>=5.7`
  and `redis-py>=8.1` (`DEFAULT_RESP_VERSION=3`), live Kombu broker handshake
  raises `unknown command 'HELLO'` and worker-broker tests skip with a
  documented BLOCKED reason while non-Kombu RESP2 Redis + Celery unit/config
  + Beat process startup checks execute live.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
import redis as sync_redis
from celery.exceptions import SoftTimeLimitExceeded
from dotenv import dotenv_values
from sqlalchemy.engine import make_url

# Enforce isolated test database BEFORE importing app modules
_env_vals = dotenv_values(".env")
_raw_db = os.environ.get("DATABASE_URL") or _env_vals.get("DATABASE_URL") or ""
if _raw_db:
    _u = make_url(_raw_db)
    if _u.database == "equnixsphere_prod":
        _u = _u.set(database="ofc360_remediation_test")
    os.environ["DATABASE_URL"] = str(_u.render_as_string(hide_password=False))

assert "equnixsphere_prod" not in os.environ.get("DATABASE_URL", ""), (
    "Refusing to run Celery certification against equnixsphere_prod"
)

# Force real Celery + Redis configuration (protocol=2 for local RedisClient & ResultBackend compatibility)
os.environ["USE_CELERY"] = "true"
os.environ["ENVIRONMENT"] = "test"
os.environ["REDIS_URL"] = "redis://localhost:6379/0?protocol=2"
os.environ["CELERY_BROKER_URL"] = "redis://localhost:6379/1"
os.environ["CELERY_RESULT_BACKEND"] = "redis://localhost:6379/2?protocol=2"

from app.core.redis_client import RedisClient  # noqa: E402
from app.services.jd_generation_jobs import _job_key  # noqa: E402
from app.workers.celery_app import (  # noqa: E402
    CELERY_AVAILABLE,
    celery_app,
    check_celery_broker_connectivity,
    check_celery_worker_health,
)
from app.workers.payroll_tasks import (  # noqa: E402
    PayrollJobTracker,
    _async_export_payroll_report,
    _execute_celery_coro,
    _is_permanent_task_error,
    _is_transient_task_error,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
QUEUES = "default,payroll,notifications,billing,resume_parsing,jd_generation"

EXPECTED_TASKS = {
    "app.workers.announcement_tasks.process_scheduled_announcements",
    "app.workers.automation_tasks.drain",
    "app.workers.billing_tasks.process_billing_webhook_event",
    "app.workers.billing_tasks.process_subscription_lifecycle",
    "app.workers.billing_tasks.reconcile_razorpay_payments",
    "app.workers.billing_tasks.retry_billing_webhooks",
    "app.workers.interview_tasks.expire_recordings",
    "app.workers.jd_generation_tasks.generate_jd_task",
    "app.workers.notification_tasks.send_email",
    "app.workers.payroll_tasks.deliver_payslips_task",
    "app.workers.payroll_tasks.export_payroll_report_task",
    "app.workers.payroll_tasks.generate_bank_file_task",
    "app.workers.payroll_tasks.generate_payslips_batch_task",
    "app.workers.payroll_tasks.generate_statutory_report_task",
    "app.workers.payroll_tasks.process_payroll_run_task",
    "app.workers.payroll_tasks.recover_abandoned_payroll_runs_task",
    "app.workers.resume_tasks.batch_screen_candidates",
    "app.workers.resume_tasks.generate_embedding",
    "app.workers.resume_tasks.parse_resume",
    "app.workers.roster_tasks.dispatch_shift_reminders",
    "app.workers.roster_tasks.drain_outbox",
    "app.workers.screening_tasks.screen_application",
}


def _detect_redis_version() -> tuple[int, ...]:
    s = socket.create_connection(("127.0.0.1", 6379), timeout=2.0)
    try:
        s.sendall(b"INFO server\r\n")
        data = s.recv(2048).decode("utf-8", errors="replace")
    finally:
        s.close()
    for line in data.splitlines():
        if line.startswith("redis_version:"):
            ver_str = line.split(":", 1)[1].strip()
            return tuple(int(p) for p in ver_str.split(".")[:3] if p.isdigit())
    return (0, 0, 0)


def _require_resp3_broker_redis() -> None:
    ver = _detect_redis_version()
    if ver < (6, 0, 0):
        pytest.skip(
            f"BLOCKED: Local Redis version {'.'.join(map(str, ver))} predates Redis 6.0 HELLO; "
            "Kombu 5.7.0 + redis-py 8.1.0 requires Redis >= 6.0 (e.g. Docker redis:7-alpine)."
        )


def _worker_env() -> dict[str, str]:
    env = dict(os.environ)
    env["USE_CELERY"] = "true"
    env["ENVIRONMENT"] = "test"
    env["REDIS_URL"] = "redis://localhost:6379/0?protocol=2"
    env["CELERY_BROKER_URL"] = "redis://localhost:6379/1"
    env["CELERY_RESULT_BACKEND"] = "redis://localhost:6379/2?protocol=2"
    env["PYTHONUNBUFFERED"] = "1"
    assert "equnixsphere_prod" not in env.get("DATABASE_URL", "")
    return env


def _spawn_worker(hostname: str) -> subprocess.Popen[str]:
    cmd = [
        sys.executable,
        "-m",
        "celery",
        "-A",
        "app.workers.celery_app",
        "worker",
        "--pool=solo",
        "--concurrency=1",
        "--without-gossip",
        "--without-mingle",
        "-Q",
        QUEUES,
        "-n",
        hostname,
        "--loglevel=INFO",
    ]
    return subprocess.Popen(
        cmd,
        cwd=str(REPO_ROOT),
        env=_worker_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _stop_proc(proc: subprocess.Popen[str] | None) -> str:
    if proc is None:
        return ""
    if proc.poll() is None:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=12)
            return out or ""
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate(timeout=5)
            return out or ""
    out, _ = proc.communicate(timeout=5)
    return out or ""


def _wait_for_worker(hostname: str, timeout: float = 45.0) -> None:
    deadline = time.monotonic() + timeout
    target = hostname if "@" in hostname else f"celery@{hostname}"
    while time.monotonic() < deadline:
        replies = celery_app.control.ping(destination=[target], timeout=1.5) or []
        if any(target in r for r in replies if isinstance(r, dict)):
            return
        time.sleep(0.75)
    raise TimeoutError(f"Celery worker {target} did not respond to ping within {timeout}s")


def test_01_celery_configuration_routes_and_beat_schedule():
    assert CELERY_AVAILABLE and celery_app is not None
    broker_status = check_celery_broker_connectivity(timeout_seconds=3.0)
    assert broker_status["celery_installed"] is True
    assert broker_status["broker_reachable"] is True
    assert celery_app.backend.client.ping() is True

    celery_app.loader.import_default_modules()
    registered = {t for t in celery_app.tasks if not t.startswith("celery.")}
    missing = EXPECTED_TASKS - registered
    assert not missing, f"Unregistered expected Celery tasks: {sorted(missing)}"

    routes = celery_app.conf.task_routes or {}
    assert routes["app.workers.payroll_tasks.*"]["queue"] == "payroll"
    assert routes["app.workers.resume_tasks.*"]["queue"] == "resume_parsing"
    assert routes["app.workers.notification_tasks.*"]["queue"] == "notifications"
    assert routes["app.workers.jd_generation_tasks.*"]["queue"] == "jd_generation"
    assert routes["app.workers.billing_tasks.*"]["queue"] == "billing"

    beat_schedule = celery_app.conf.beat_schedule or {}
    assert len(beat_schedule) >= 9
    for entry_name, cfg in beat_schedule.items():
        assert cfg["task"] in registered, f"Beat job {entry_name} targets unknown task {cfg['task']}"


def test_02_retry_classification_timeout_guards_and_soft_timeout_behavior():
    from redis.exceptions import ConnectionError as RedisConnectionError
    from sqlalchemy.exc import OperationalError

    assert _is_transient_task_error(TimeoutError("db timed out")) is True
    assert _is_transient_task_error(RedisConnectionError("redis dropped")) is True
    assert _is_transient_task_error(OperationalError("SELECT 1", {}, Exception("conn lost"))) is True
    assert _is_permanent_task_error(ValueError("bad payroll state")) is True
    assert _is_transient_task_error(SoftTimeLimitExceeded()) is False

    celery_app.loader.import_default_modules()
    jd_task = celery_app.tasks["app.workers.jd_generation_tasks.generate_jd_task"]
    assert jd_task.soft_time_limit == 900
    assert jd_task.time_limit == 930
    payroll_task = celery_app.tasks["app.workers.payroll_tasks.process_payroll_run_task"]
    assert payroll_task.acks_late is True
    assert payroll_task.max_retries == 3

    class DummyReq:
        id = "dummy-id"
        retries = 0

    class RetryTriggered(Exception):
        pass

    class FakeTask:
        request = DummyReq()
        max_retries = 3

        def retry(self, exc, countdown):
            raise RetryTriggered(f"countdown={countdown}:{type(exc).__name__}")

    async def _raise_transient():
        raise TimeoutError("transient")

    async def _raise_permanent():
        raise ValueError("permanent")

    with pytest.raises(RetryTriggered):
        _execute_celery_coro(FakeTask(), _raise_transient(), task_label="cert_transient")

    with pytest.raises(ValueError, match="permanent"):
        _execute_celery_coro(FakeTask(), _raise_permanent(), task_label="cert_permanent")


def test_03_redis_reconnect_and_payroll_job_tracker_idempotency():
    async def _verify_redis_and_idempotency():
        client = RedisClient()
        assert await client.connect() is True
        test_key = f"cert:reconnect:{uuid.uuid4().hex}"
        assert await client.set(test_key, "phase1", ttl_seconds=60) is True
        assert await client.get(test_key) == "phase1"
        await client.disconnect()
        assert client._connected is False
        assert await client.connect() is True
        assert await client.get(test_key) == "phase1"
        await client.delete(test_key)
        await client.disconnect()

        job_id = f"cert_idem_{uuid.uuid4().hex[:10]}"
        expected_cached = {"export_id": str(uuid.uuid4()), "file_name": "cert_cached.csv"}
        await PayrollJobTracker.update_job(job_id, "COMPLETED", progress=100, result=expected_cached)
        stored = await PayrollJobTracker.get_job(job_id)
        assert stored is not None and stored["status"] == "COMPLETED"
        idem_result = await _async_export_payroll_report(
            str(uuid.uuid4()), "summary", "csv", {}, job_id, company_id_str=None
        )
        assert idem_result == expected_cached

    asyncio.run(_verify_redis_and_idempotency())


def test_04_celery_beat_process_startup(tmp_path: Path):
    schedule_file = tmp_path / "celerybeat-schedule"
    cmd = [
        sys.executable,
        "-m",
        "celery",
        "-A",
        "app.workers.celery_app",
        "beat",
        "--schedule",
        str(schedule_file),
        "--loglevel=INFO",
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(REPO_ROOT),
        env=_worker_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        time.sleep(4.0)
        assert proc.poll() is None, f"Celery Beat exited early:\n{_stop_proc(proc)}"
    finally:
        logs = _stop_proc(proc)
    assert "celery beat" in logs.lower() and "starting" in logs.lower()


def test_05_live_worker_queues_and_restart_recovery_requires_redis6():
    _require_resp3_broker_redis()

    worker_name = f"celery@cert_w1_{uuid.uuid4().hex[:6]}"
    proc = _spawn_worker(worker_name)
    try:
        _wait_for_worker(worker_name, timeout=50.0)
        health = check_celery_worker_health(timeout_seconds=2.5)
        assert health["broker_reachable"] is True
        assert health["workers_alive"] >= 1
        assert worker_name in health["worker_names"]

        insp = celery_app.control.inspect(destination=[worker_name], timeout=3.0)
        worker_registered = set((insp.registered() or {}).get(worker_name, []))
        assert not (EXPECTED_TASKS - worker_registered)

        subscribed_queues = {q["name"] for q in (insp.active_queues() or {}).get(worker_name, [])}
        assert {"default", "payroll", "notifications", "billing", "resume_parsing", "jd_generation"} <= subscribed_queues

        assert isinstance(celery_app.send_task("app.workers.roster_tasks.drain_outbox", kwargs={"batch_size": 5}).get(timeout=25), dict)
        assert isinstance(celery_app.send_task("app.workers.announcement_tasks.process_scheduled_announcements").get(timeout=25), dict)
        assert isinstance(celery_app.send_task("app.workers.automation_tasks.drain").get(timeout=25), dict)
        assert isinstance(celery_app.send_task("app.workers.interview_tasks.expire_recordings").get(timeout=25), int)
        celery_app.send_task("app.workers.payroll_tasks.recover_abandoned_payroll_runs_task").get(timeout=30)
        assert isinstance(celery_app.send_task("app.workers.billing_tasks.retry_billing_webhooks").get(timeout=25), dict)
        res_email = celery_app.send_task(
            "app.workers.notification_tasks.send_email",
            args=["cert-verify@invalid.local", "OFC360 Celery Cert", "<p>Cert email task test</p>"],
        ).get(timeout=25)
        assert res_email == {"to": "cert-verify@invalid.local", "sent": False}

        r0 = sync_redis.from_url("redis://localhost:6379/0", protocol=2, decode_responses=True)
        jd_job_id = str(uuid.uuid4())
        r0.set(
            _job_key(jd_job_id),
            json.dumps({
                "job_id": jd_job_id,
                "owner": str(uuid.uuid4()),
                "company": str(uuid.uuid4()),
                "state": "QUEUED",
                "created_at": time.time() - 600,
                "active_key": f"ai_jd:active:cert:{jd_job_id}",
                "payload": {},
                "company_context": None,
                "result": None,
                "error": None,
            }),
            ex=120,
        )
        celery_app.send_task("app.workers.jd_generation_tasks.generate_jd_task", args=[jd_job_id], queue="jd_generation").get(timeout=25)
        stored_jd = json.loads(r0.get(_job_key(jd_job_id)) or "{}")
        r0.delete(_job_key(jd_job_id))
        r0.close()
        assert stored_jd.get("error", {}).get("code") == "AI_QUEUE_TIMEOUT"
    finally:
        _stop_proc(proc)

    w2_name = f"celery@cert_w2_{uuid.uuid4().hex[:6]}"
    queued_default = celery_app.send_task("app.workers.roster_tasks.drain_outbox", kwargs={"batch_size": 5})
    queued_payroll = celery_app.send_task("app.workers.payroll_tasks.recover_abandoned_payroll_runs_task")
    proc2 = _spawn_worker(w2_name)
    try:
        _wait_for_worker(w2_name, timeout=50.0)
        assert isinstance(queued_default.get(timeout=25), dict)
        queued_payroll.get(timeout=30)
    finally:
        _stop_proc(proc2)
