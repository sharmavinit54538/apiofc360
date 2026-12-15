"""Celery application configuration for OFC360 background processing."""

from __future__ import annotations

import logging
import os
import ssl
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from app.core.config import settings

logger = logging.getLogger(__name__)


def redact_broker_url(url: str | None) -> str:
    """Return broker/backend URL with embedded password masked for safe logging."""
    if not url:
        return "<unconfigured>"
    try:
        parts = urlsplit(str(url))
        if parts.password is None:
            return str(url)
        auth = f"{parts.username}:***@" if parts.username else ":***@"
        host_port = f"{parts.hostname or ''}{f':{parts.port}' if parts.port else ''}"
        return urlunsplit((parts.scheme, f"{auth}{host_port}", parts.path, parts.query, parts.fragment))
    except Exception:
        return "<redacted-url>"


def _redis_ssl_options(url: str | None) -> dict[str, Any] | None:
    """Build TLS configuration dict when a Redis URL uses the ``rediss://`` scheme."""
    if not str(url or "").lower().startswith("rediss://"):
        return None
    mode = str(os.getenv("REDIS_SSL_CERT_REQS") or "required").strip().lower()
    cert_map = {
        "required": ssl.CERT_REQUIRED,
        "optional": ssl.CERT_OPTIONAL,
        "none": ssl.CERT_NONE,
    }
    return {"ssl_cert_reqs": cert_map.get(mode, ssl.CERT_REQUIRED)}


try:
    from celery import Celery
    from kombu import Queue

    _broker_url = os.getenv("CELERY_BROKER_URL") or settings.CELERY_BROKER_URL
    _backend_url = os.getenv("CELERY_RESULT_BACKEND") or settings.CELERY_RESULT_BACKEND
    _redis_schemes = ("redis://", "rediss://", "sentinel://")

    celery_app = Celery(
        "ofc360",
        broker=_broker_url,
        backend=_backend_url,
        include=[
            "app.workers.resume_tasks",
            "app.workers.screening_tasks",
            "app.workers.automation_tasks",
            "app.workers.notification_tasks",
            "app.workers.payroll_tasks",
            "app.workers.jd_generation_tasks",
            "app.workers.announcement_tasks",
            "app.workers.roster_tasks",
            "app.workers.interview_tasks",
            "app.workers.billing_tasks",
        ],
    )

    _vis_timeout = max(3600, int(settings.CELERY_TASK_TIME_LIMIT) + 300)
    _conf_updates: dict[str, Any] = dict(
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        timezone="UTC",
        enable_utc=True,
        task_soft_time_limit=settings.CELERY_TASK_SOFT_TIME_LIMIT,
        task_time_limit=settings.CELERY_TASK_TIME_LIMIT,
        worker_prefetch_multiplier=1,  # Fairness for long tasks
        task_acks_late=True,           # Re-queue on worker crash
        task_acks_on_failure_or_timeout=True,
        task_reject_on_worker_lost=True,
        task_track_started=True,
        worker_send_task_events=True,
        worker_cancel_long_running_tasks_on_connection_loss=True,
        worker_max_tasks_per_child=250,
        worker_proc_alive_timeout=30.0,
        result_expires=86400,          # Results expire after 24 hours
        result_persistent=True,
        broker_connection_retry_on_startup=True,
        broker_connection_retry=True,
        broker_connection_max_retries=None,  # worker must recover after prolonged broker outage
        broker_pool_limit=10,
        redis_max_connections=20,
        result_backend_always_retry=True,
        result_backend_max_retries=5,
        visibility_timeout=_vis_timeout,
    )
    if str(_broker_url or "").startswith(_redis_schemes):
        _conf_updates["broker_transport_options"] = {
            "visibility_timeout": _vis_timeout,
            "socket_connect_timeout": 5,
            "socket_timeout": 5,
            "retry_on_timeout": True,
            "health_check_interval": 30,
        }
        _broker_ssl = _redis_ssl_options(_broker_url)
        if _broker_ssl is not None:
            _conf_updates["broker_use_ssl"] = _broker_ssl
    if str(_backend_url or "").startswith(_redis_schemes):
        _conf_updates["result_backend_transport_options"] = {
            "visibility_timeout": _vis_timeout,
            "socket_connect_timeout": 5,
            "socket_timeout": 5,
            "retry_on_timeout": True,
            "health_check_interval": 30,
        }
        _backend_ssl = _redis_ssl_options(_backend_url)
        if _backend_ssl is not None:
            _conf_updates["redis_backend_use_ssl"] = _backend_ssl

    celery_app.conf.update(
        **_conf_updates,
        task_queues=(
            Queue("default", durable=True),
            Queue("payroll", durable=True),
            Queue("resume_parsing", durable=True),
            Queue("notifications", durable=True),
            Queue("jd_generation", durable=True),
            Queue("billing", durable=True),
        ),
        task_routes={
            "app.workers.payroll_tasks.*": {"queue": "payroll"},
            "app.workers.resume_tasks.*": {"queue": "resume_parsing"},
            "app.workers.notification_tasks.*": {"queue": "notifications"},
            "app.workers.jd_generation_tasks.*": {"queue": "jd_generation"},
            "app.workers.billing_tasks.*": {"queue": "billing"},
        },
        task_default_queue="default",
        beat_schedule={
            "expire-ai-interview-recordings": {
                "task": "app.workers.interview_tasks.expire_recordings",
                "schedule": 3600.0,
            },
            "execute-durable-automation": {
                "task": "app.workers.automation_tasks.drain",
                "schedule": 15.0,
            },
            "recover-abandoned-payroll-claims": {
                "task": "app.workers.payroll_tasks.recover_abandoned_payroll_runs_task",
                "schedule": 60.0,
            },
            "process-scheduled-announcements": {
                "task": "app.workers.announcement_tasks.process_scheduled_announcements",
                "schedule": 30.0,
            },
            "drain-roster-notification-outbox": {
                "task": "app.workers.roster_tasks.drain_outbox",
                "schedule": 20.0,
            },
            "dispatch-upcoming-shift-reminders": {
                "task": "app.workers.roster_tasks.dispatch_shift_reminders",
                "schedule": 300.0,
            },
            "retry-billing-webhooks": {
                "task": "app.workers.billing_tasks.retry_billing_webhooks",
                "schedule": 60.0,
            },
            "reconcile-razorpay-payments": {
                "task": "app.workers.billing_tasks.reconcile_razorpay_payments",
                "schedule": 900.0,
            },
            "process-subscription-lifecycle": {
                "task": "app.workers.billing_tasks.process_subscription_lifecycle",
                "schedule": 1800.0,
            },
        },
    )

    CELERY_AVAILABLE = True
    if settings.USE_CELERY:
        logger.info(
            "Celery enabled and configured (broker=%s, backend=%s)",
            redact_broker_url(_broker_url),
            redact_broker_url(_backend_url),
        )
        if os.name == "nt":
            logger.info(
                "Windows Celery notice: prefork pool is unsupported on native Windows; "
                "run local Celery workers with '--pool=solo' or inside WSL2/Docker Linux containers for production."
            )
    else:
        logger.debug(
            "Celery package installed (USE_CELERY=false — using tracked in-process asyncio fallback in local dev)"
        )

except ImportError:
    logger.warning(
        "celery package is not installed — Celery background task execution disabled (install celery[redis] or set USE_CELERY=false for in-process fallback)"
    )
    celery_app = None  # type: ignore[assignment]
    CELERY_AVAILABLE = False


def check_celery_broker_connectivity(timeout_seconds: float = 2.0) -> dict[str, Any]:
    """Validate Celery availability and broker reachability without exposing credentials."""
    broker_url = os.getenv("CELERY_BROKER_URL") or settings.CELERY_BROKER_URL
    backend_url = os.getenv("CELERY_RESULT_BACKEND") or settings.CELERY_RESULT_BACKEND
    status_info: dict[str, Any] = {
        "celery_installed": CELERY_AVAILABLE,
        "enabled": bool(settings.USE_CELERY),
        "broker_url": redact_broker_url(broker_url),
        "result_backend": redact_broker_url(backend_url),
        "broker_reachable": False,
        "error": None,
    }
    if not CELERY_AVAILABLE or celery_app is None:
        status_info["error"] = "celery package is not installed"
        return status_info

    try:
        if str(broker_url or "").startswith(("redis://", "rediss://")):
            import redis as sync_redis

            ssl_opts = _redis_ssl_options(str(broker_url)) or {}
            client = sync_redis.Redis.from_url(
                str(broker_url),
                protocol=2,
                socket_connect_timeout=min(float(timeout_seconds), 1.5),
                socket_timeout=min(float(timeout_seconds), 1.5),
                **ssl_opts,
            )
            try:
                status_info["broker_reachable"] = bool(client.ping())
            finally:
                client.close()
        else:
            with celery_app.connection_for_write() as conn:
                conn.ensure_connection(max_retries=0, interval_start=0, timeout=timeout_seconds)
            status_info["broker_reachable"] = True
    except Exception as exc:
        status_info["error"] = f"{type(exc).__name__}: {exc}"
    return status_info


def check_celery_worker_health(timeout_seconds: float = 1.5) -> dict[str, Any]:
    """Ping active Celery workers without hanging when Redis or workers are offline."""
    broker_check = check_celery_broker_connectivity(timeout_seconds=timeout_seconds)
    info: dict[str, Any] = {
        **broker_check,
        "workers_alive": 0,
        "worker_names": [],
    }
    if not broker_check["broker_reachable"] or celery_app is None:
        return info
    try:
        replies = celery_app.control.ping(timeout=timeout_seconds) or []
        names = sorted(name for item in replies if isinstance(item, dict) for name in item.keys())
        info["worker_names"] = names
        info["workers_alive"] = len(names)
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info
