# Redis & Celery Worker Failover Verification Report

## Status: PARTIAL / BLOCKED (Local Failover & Production Guard Verified; Multi-Worker Redis Crash Redelivery BLOCKED Locally)

Implemented in [celery_app.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/workers/celery_app.py) and verified via [payroll_celery_local_smoke.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/scripts/payroll_celery_local_smoke.py) and [test_payroll_reaudit_unit.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_reaudit_unit.py).

## 1. Environment Blocker

- Local TCP probe to `127.0.0.1:6379` returned `REDIS_6379_OPEN: False`.
- No Redis server, Memurai service, or Docker container runtime is installed/running on the verification host.
- Consequently, **live Redis Sentinel / Redis broker + multi-worker Celery `SIGKILL` redelivery across Redis Cluster could not be executed (`BLOCKED`)** (`"redis_rabbitmq_crash_redelivery_verified": false`).

## 2. Implemented Code Remediation & Local Verification

- **Fail-Closed Broker Transport Scoping (`app/workers/celery_app.py`)**:
  - Updated broker/result backend transport configuration so Redis-specific `broker_transport_options` and `result_backend_transport_options` are only applied when the configured URL scheme is `redis://`, `rediss://`, or `sentinel://`, and reads env-overridable URL settings cleanly while keeping `task_acks_late=True` and `task_reject_on_worker_lost=True`.
- **Production Inline Bypass Guard Verified (`test_payroll_reaudit_unit.py`)**:
  - Unit suite confirms production endpoints fail closed with `HTTP 503` when `USE_CELERY=false` or when Redis/Celery dispatch fails in `production` (no silent fallback to synchronous in-request execution for async run jobs).
- **Post-Final-Edit Kombu SQLite + Disposable PostgreSQL 18 Smoke (`scripts/payroll_celery_local_smoke.py`)**:
  - Executed after final edits against PostgreSQL `127.0.0.1:55441/payroll_verify_f0d28ca51a70`:
    - `broker`: `"Kombu SQLite"`
    - `worker_pool`: `"solo"`
    - `deliveries`: `3` (verifies duplicate delivery / retry idempotency against DB locks & unique constraints)
    - `counts`: `{"payslips": 1, "postings": 1, "commits": 1}`
    - `redis_rabbitmq_crash_redelivery_verified`: `false`

## 3. Production Release Condition

Before production cutover, execute multi-worker `worker --pool=prefork` `SIGKILL` redelivery and broker-failover drills against managed staging Redis (`rediss://` or Sentinel) with monitoring for stuck `PROCESSING` heartbeats.
