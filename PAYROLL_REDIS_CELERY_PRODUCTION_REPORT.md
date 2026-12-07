# OFC360 Payroll Redis & Celery Production Readiness Report (Task 01)

- **Repository**: `C:\Users\Dell\OneDrive\Desktop\ofcb\apiofc360` (branch `dev`)
- **Code / Container Topology / Unit Verification**: **`COMPLETE`** (`tests/test_redis_celery_production_integration.py`: `4 passed, 1 skipped`)
- **Live Redis Multi-Worker Execution**: **`BLOCKED`** on local Windows host (`redis-server`, `redis-cli`, `memurai`, Docker runtime, and WSL2 are absent; TCP `127.0.0.1:6379` actively refused).

## 1. Environment Availability Probe (Local Windows Host)

- `redis-server`, `redis-cli`, `memurai`, `docker`: All missing / not installed.
- `wsl`: Windows Subsystem for Linux is not installed.
- `127.0.0.1:6379`: `TcpTestSucceeded=False`.
- Compliance Boundary: Per project rules, no unapproved external runtime was bypassed and neither SQLite broker nor solo-worker execution is claimed as proof of distributed Redis production semantics.

## 2. Hardened Celery & Redis Configuration ([`app/workers/celery_app.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/workers/celery_app.py))

| Requirement | Verified Setting / Implementation |
| :--- | :--- |
| **Serializer & Content Safety** | `task_serializer="json"`, `result_serializer="json"`, `accept_content=["json"]` (no pickle deserialization) |
| **Late Acknowledgment & Worker Loss** | `task_acks_late=True`, `task_acks_on_failure_or_timeout=True`, `task_reject_on_worker_lost=True`, `worker_prefetch_multiplier=1`, `worker_cancel_long_running_tasks_on_connection_loss=True` |
| **Visibility & Result Persistence** | `broker_transport_options={"visibility_timeout": ..., "socket_connect_timeout": 5, "socket_timeout": 5, "retry_on_timeout": True, "health_check_interval": 30}`, `result_persistent=True` |
| **TLS (`rediss://`) Support** | `_redis_ssl_options()` enforces `ssl.CERT_REQUIRED` by default (configurable via `REDIS_SSL_CERT_REQS`) for both `broker_use_ssl` and `redis_backend_use_ssl` |
| **Durable Queue Routing** | Explicit durable `kombu.Queue` declarations (`default`, `payroll`, `resume_parsing`, `notifications`, `jd_generation`); `app.workers.payroll_tasks.*` routed to `queue="payroll"` |
| **Worker Lifecycle & Health** | `worker_max_tasks_per_child=250`, `worker_proc_alive_timeout=30.0`, credential-redacting `redact_broker_url()`, bounded fail-fast `check_celery_broker_connectivity()` (~2.6s offline fail-fast via `sync_redis.Redis.from_url(..., socket_connect_timeout<=1.5)`) and `check_celery_worker_health()` |

## 3. Retry Classification & Production Fail-Closed Dispatch ([`app/workers/payroll_tasks.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/workers/payroll_tasks.py))

- **Transient vs Permanent Classification**: `_is_transient_task_error` recognizes `TimeoutError`, `ConnectionError`, `OSError`, SQLAlchemy `OperationalError`, `InterfaceError`, `DBAPIError(connection_invalidated=True)`, `RedisError`, and `KombuOperationalError`; `_is_permanent_task_error` rejects business/state/validation errors (`ValueError`, `HTTPException`, etc.) without fruitless retry loops.
- **Bounded Backoff & Jitter**: Exponential backoff with jitter capped at `60` seconds and bounded `max_retries=3`. Exhausting retries propagates terminal error without infinite requeue.
- **Production Fallback Guard**: `_send_or_fallback()` strictly forbids in-process asyncio fallback in `production` / `staging` when Celery is disabled or unreachable, returning `HTTP 503`.
- **Database Idempotency & Crash Recovery (`PostgreSQL`)**: Existing PostgreSQL worker tests (`tests/test_payroll_worker_recovery.py`) prove transactional claim locking, lease expiration recovery, triple-delivery idempotency, and subprocess `SIGKILL` crash safety at database commit boundaries.

## 4. Production Deployment Artifact ([`deploy/docker-compose.payroll.yml`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/deploy/docker-compose.payroll.yml))

Authored clean multi-container Compose topology for Linux CI/staging sign-off:
- `postgres:18-alpine` (supports `btree_gist` natively)
- `redis:7-alpine` with password auth (`--requirepass`) & append-only durability (`--appendonly yes --appendfsync everysec`)
- FastAPI `api` service (`USE_CELERY=true`, healthcheck on `/health/live`)
- **Two independent prefork workers**: `celery-worker-payroll-1` (`payroll1@%h`) and `celery-worker-payroll-2` (`payroll2@%h`), `--pool=prefork --concurrency=4 -Q payroll,default,notifications`, `stop_grace_period: 60s`
- `celery-beat` scheduler

## 5. Exact Remaining Verification Before Live Redis Production Cutover

Once deployed to Linux/Docker staging with `PAYROLL_REDIS_TEST_URL` set, run `pytest tests/test_redis_celery_production_integration.py` (including currently skipped `test_live_redis_multiworker_redelivery_when_configured`) plus multi-worker kill (`SIGKILL` worker 1 mid-task -> verify redelivery to worker 2, zero duplicate payslips, Redis restart recovery, and graceful shutdown).
