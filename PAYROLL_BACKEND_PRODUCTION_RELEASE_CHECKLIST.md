# OFC360 Payroll Backend — Production Release Checklist

- **Target Environment**: Production Backend (`https://api.ofc360.com`), branch `dev`, Alembic head `20261207100002`
- **Scope**: Backend API, PostgreSQL schema, Celery/Redis workers, Statutory engine, Security & DR (Frontend excluded).

## A. Completed Backend Code & Local Disposable PG Verification

- [x] **Bytecode & Payroll AST Lint Clean**: `compileall` RC=0, payroll production `ruff E9,F63,F7,F82,F811` = 0 errors, `git diff --check` clean ([`PAYROLL_FINAL_TEST_RESULTS.txt`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/PAYROLL_FINAL_TEST_RESULTS.txt) Sec 1).
- [x] **Authoritative Payroll & Statutory Unit/SQLite Suites Pass**: `193` baseline (`Sec 2`) + `95` statutory/OpenAPI/Celery (`Sec 3`, 1 skipped live Redis) + `268` post-hardening (`Sec 4A`) + `15` registry/bank formats (`Sec 5`) = **`571 passed`** (`1 skipped`).
- [x] **Live Disposable PG 18 Integration Suites Pass**: `68` (`Sec 6A`) + `38` (`Sec 6B`) = **`106 passed, 0 failed`** covering concurrency, OS-kill crash recovery, financial reservations, reversals, legacy guards, gratuity, webhooks, CA sign-off workflow, security, and E2E runs.
- [x] **Global OpenAPI Serialization Healthy**: `2,017` paths, `1,603` schemas, `0` ForwardRef, `214` v2 & `213` v1 payroll paths (`test_openapi_generation.py` passed).
- [x] **Payroll Schema Parity Achieved**: `inspect_schema_drift()` returns `schema_drift: false` (`missing_tables: 0`, `missing_columns: 0`, revision `20261207100002`); `0` payroll ORM/migration diffs.
- [x] **Decimal Monetary Precision & Reversal Integrity**: Zero binary floats in payroll arithmetic; `salary_processing.py` & `employee_payroll_service.py` converted to quantized `Decimal`; `gross - deductions == net` verified down to `1` paise across `10,000`-employee and `8`-tenant concurrent runs.
- [x] **Multi-Tier Load & Memory Targets Met**: `10,000` employees processed in `15.974 s` (`626.017 emp/s`), `8` concurrent tenants (`2,000` emp) in `3.45 s` wall time, peak RSS `568.36 MB`.
- [x] **Backup & Restore Verified**: `pg_dump -Fc` (`4.40 s`, `33.19 MB`) -> `pg_restore` (`29.83 s`) verified with 14/14 table & paise/INR checksum parity.
- [x] **Security & Monitoring Verified**: RBAC (`SUPER_ADMIN` blocked from tenant runs, disabled/revoked user token rejection), CSP/HSTS/XFO/NOSNIFF headers, encrypted PII/bank masking, CSV/NEFT sanitization, `/api/v2/payroll/monitoring/health` & `/health/ready` fail-fast Redis timeouts (`2.597s`).

## B. Mandatory Pre-Deployment Gates (Linux Staging / Operations)

- [ ] **Execute `alembic upgrade head` on Linux Staging PostgreSQL 18 (`base -> 20261207100002`)**: Confirm `btree_gist` extension + leave exclusion constraint (`20261207100000`) succeed without Windows host DLL restrictions (`alembic upgrade head` on empty DB).
- [ ] **Take Full Pre-Migration Production Snapshot**: Create verified `pg_dump -Fc` backup of production DB prior to running migrations; verify checksum & backup readability.
- [ ] **Run Live Redis + 2+ Celery Workers Failover Suite in Staging**: Set `PAYROLL_REDIS_TEST_URL`, bring up `deploy/docker-compose.payroll.yml` with Redis auth/TLS & >=2 workers (`payroll` + default queues), and verify `test_live_redis_multiworker_redelivery_when_configured`, worker crash redelivery, and Redis restart recovery.
- [ ] **Record External Independent CA Statutory Sign-Off**: Practising CA reviews [`PAYROLL_STATUTORY_VALIDATION_PACKAGE.md`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/PAYROLL_STATUTORY_VALIDATION_PACKAGE.md), records external approval via `POST /api/v2/payroll/statutory/ca-signoff/external`, clearing `needs_ca_validation_*` flags so `get_gate_status()` returns `release_approved: true`.
- [ ] **Production Environment Configuration Verification**: Confirm `ENVIRONMENT=production`, `USE_CELERY=true`, strong `>=32`-char `SECRET_KEY` and `FIELD_ENCRYPTION_KEY`, `JWT_ALGORITHM=RS256` with valid RSA PEM keys, TLS `rediss://` for `REDIS_URL`/`CELERY_BROKER_URL`/`CELERY_RESULT_BACKEND`, `PAYROLL_PSP_PAYOUTS_ENABLED=false` (unless Gate C below is completed), and Prometheus/Alertmanager polling `/health/ready` & `/api/v2/payroll/monitoring/health`.

## C. Additional Gate ONLY If Enabling Automated PSP Salary Disbursements (`PAYROLL_PSP_PAYOUTS_ENABLED=true`)

- [ ] Provision live PSP API credentials, webhook HMAC secret, and fixed egress IP allowlist.
- [ ] Execute staging end-to-end disbursement test covering timeout (`UNKNOWN` -> `409` retry lock -> `/sync-psp-status`), duplicate webhook replay rejection via `payout_webhook_events`, and UTR reconciliation.
