# OFC360 Payroll Production Monitoring & Alerting Report (Task 11)

- **Repository**: `C:\Users\Dell\OneDrive\Desktop\ofcb\apiofc360` (branch `dev`)
- **Status**: **`COMPLETE`** (actionable health probes & payroll telemetry endpoints verified; Redis/Celery worker alert behavior tested offline in fail-closed mode and awaits live Redis staging metrics)

## 1. Dependency-Truthful Readiness Probes ([`app/core/readiness.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/core/readiness.py))

- **`GET /health/live`**: Process liveness probe (`200 {"status": "alive"}`).
- **`GET /health/ready`** (`readiness(engine)`):
  - **`database`**: Real PostgreSQL query verification (`inspect_schema_drift` within `5s` timeout).
  - **`schema` & `schema_drift`**: Compares `alembic_version` against repository `expected_revisions()` (`["20261207100002"]`) and inspects `information_schema.columns` across all ORM tables in `Base.metadata` for zero missing tables or columns.
  - **`redis`**: Bounded `2s` ping when connected.
  - **`celery_broker`**: Calls bounded `check_celery_broker_connectivity()` (~`2.6s` offline fail-fast via `redis.from_url` when Redis URL is unreachable) whenever `settings.USE_CELERY == True`.
  - **Fail-Closed Guarantee**: Returns `HTTP 503` with `ready: false` whenever DB, schema parity, Redis (in production / `USE_CELERY=true`), or Celery broker fails (`tests/test_payroll_security_and_monitoring.py` verified `503` when `USE_CELERY=True` and broker offline).

## 2. Payroll Domain Telemetry & Alerting ([`app/api/v2/payroll/monitoring.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/monitoring.py))

Authenticated tenant telemetry endpoint **`GET /api/v2/payroll/monitoring/health`** (requires `PAYROLL_READ`, `PAYROLL_REPORTS`, or `PAYROLL_SETTINGS_MANAGE`; blocks unauthenticated callers (`401`), disabled users (`401`/`403`), revoked tokens (`401`), and platform `SUPER_ADMIN` (`403`)):

- **Sanitized Dependency Telemetry**: Reports PostgreSQL server version (`SHOW server_version`), `readiness` flags (`database`, `schema`, `redis`, `celery_broker`, `schema_drift`, revision lists), and credential-redacted Celery status (`workers_alive`, `worker_names`, redacted `broker_url`/`result_backend`).
- **Operational Financial & Queue Metrics (Zero PII / Zero Salary Amounts / Zero Secrets)**:
  - `stuck_processing_runs` (`PayrollRun.status == 'PROCESSING'` updated `> 15 minutes` ago)
  - `failed_runs` (`PayrollRun.status == 'FAILED'`)
  - `failed_payment_items` (`PaymentBatchItem.status == 'FAILED'` with `repayout_batch_id IS NULL`)
  - `unknown_payout_items` (`PaymentBatchItem.status == 'UNKNOWN'`)
  - `unreconciled_payment_batches` (`SUBMITTED`, `PROCESSING`, `PARTIAL`, `PAID`, `FAILED` pending reconciliation closure)
  - `ca_compliance_gate_approved` & `ca_compliance_gate_status`
  - `process_rss_mb` (via `psutil` or cross-platform `K32GetProcessMemoryInfo` / `resource.getrusage` fallback)
- **Actionable Alert Catalog Emitted in Payload**:

| Alert Code | Severity | Trigger Condition | Recommended Operator Action |
| :--- | :---: | :--- | :--- |
| `DB_SCHEMA_DRIFT` | `CRITICAL` | Alembic revision mismatch or missing tables/columns | Halt traffic & run `alembic upgrade head` in deployment window |
| `DB_UNAVAILABLE` | `CRITICAL` | PostgreSQL connectivity probe failed | Check DB primary availability & asyncpg pool saturation |
| `UNKNOWN_PAYOUT_ITEMS` | `CRITICAL` | One or more legacy `PaymentBatchItem.status == 'UNKNOWN'` | Reconcile manually via bank statement / UTR verification (`POST /payment-batches/{batchId}/reconcile`); do NOT retry item blind |
| `STUCK_PAYROLL_RUNS` | `HIGH` | `PayrollRun` stuck in `PROCESSING > 15m` | Inspect worker lease & run `recover-abandoned-payroll-claims` |
| `CA_COMPLIANCE_GATE_OPEN` | `HIGH` | Tenant lacks valid, unexpired, rule-hash-matching CA signoff | Submit verified CA approval on `/statutory/ca-signoff/external` before release |
| `FAILED_PAYROLL_RUNS` | `MEDIUM` | `PayrollRun.status == 'FAILED'` | Inspect validation/calculation error & revalidate |
| `FAILED_PAYMENT_ITEMS` | `MEDIUM` | Unreplaced `PaymentBatchItem.status == 'FAILED'` | Verify employee IFSC/account & trigger `retry-failed` once root cause fixed |
