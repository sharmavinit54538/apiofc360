# OFC360 Payroll Celery Worker Verification

## Status: NOT VERIFIED for Redis production topology

### Environment availability recheck — 2026-12-05

No `redis-server`, `redis-cli`, Docker, or Memurai executable was found in PATH; no Redis/Memurai Windows service is registered, and `127.0.0.1:6379` refused/unavailable during a bounded socket probe. Therefore a Redis-backed worker run cannot be launched from this environment without provisioning an external runtime. No Redis dependency was installed and no external service was contacted.

### Finding CEL-01 — Real broker and worker delivery/recovery

- **Root cause:** Available local smoke coverage uses a SQLite broker and does not exercise Redis/RabbitMQ visibility timeout, broker failover, or the supported production worker pool.
- **Modified files:** None to Celery configuration in this remediation.
- **Evidence:** `tests/test_payroll_worker_recovery.py` passed 10 tests within the 158-test PostgreSQL regression run, covering PostgreSQL worker claim/commit crash recovery. The SQLite-broker local smoke is not evidence of Redis delivery semantics.
- **Remaining risks:** Redis-backed isolated deployment, queue routing, duplicate delivery, retry/backoff, visibility timeout, worker shutdown/restart, and production pool need end-to-end verification. No worker concurrency recommendation is certified from this run.
- **Status:** NOT VERIFIED.

Do not mark worker infrastructure ready based solely on database crash-recovery tests. Before release, run an isolated Redis + PostgreSQL + Celery worker suite using the intended queue names and deployment pool, and verify task registration, idempotency, retries, dead-letter/failed-job alerting, and graceful shutdown.
