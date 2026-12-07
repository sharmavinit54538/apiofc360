# OFC360 Payroll Backend — Production Release Checklist

- **Target Environment**: Production Backend (`https://api.ofc360.com`), branch `dev`, Alembic head `20261207100002`
- **Disbursement Policy**: **Bank-File-Based Salary Disbursement Only** (`ICICI` / `HDFC` / `SBI` / `NEFT`); Automated Direct PSP Salary Payout = **`NOT APPLICABLE`**
- **Scope**: Backend API, PostgreSQL schema, Celery/Redis workers, Statutory engine, Security & DR (Frontend excluded).

## A. Completed Backend Code & Local Disposable PG Verification

- [x] **Bytecode & Payroll AST Lint Clean**: `compileall` RC=0, payroll production `ruff E9,F63,F7,F82,F811` = 0 errors, `git diff --check` clean ([`PAYROLL_FINAL_TEST_RESULTS.txt`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/PAYROLL_FINAL_TEST_RESULTS.txt) Sec 1).
- [x] **Authoritative Payroll, Bank-File & Billing Suites Pass**: `193` baseline (`Sec 2`) + `95` statutory/OpenAPI/Celery (`Sec 3`, 1 skipped live Redis) + `268` post-hardening (`Sec 4A`) + `15` registry/bank formats (`Sec 5`) + `24` SaaS Razorpay subscription preservation (`Sec 9`) = **`595 passed`** (`1 skipped`).
- [x] **Live Disposable PG 18 Integration Suites Pass**: `68` (`Sec 6A`) + `38` (`Sec 6B`) = **`106 passed, 0 failed`** covering concurrency, OS-kill crash recovery, financial reservations, reversals, legacy guards, gratuity, retired PSP `410`/`404` & `BANK_FILE` e2e lifecycle, CA sign-off workflow, and security.
- [x] **Direct RazorpayX PSP Salary Payouts Retired Cleanly**: `RazorpayXPayoutAdapter`, `RAZORPAYX_*` env dependencies, and webhook ingestion removed; `/dispatch-psp` & `/sync-psp-status` return `410 Gone`; `/payment-batches/webhooks/{provider}` returns `404 Not Found`; historical audit/transaction records and applied Alembic migrations preserved untouched.
- [x] **Global OpenAPI Serialization Healthy**: `2,014` paths, `1,603` schemas, `0` ForwardRef, `211` `/api/v2/payroll` & `213` `/api/v1/payroll` paths, zero retired PSP routes in published OpenAPI (`test_openapi_generation.py` passed).
- [x] **Payroll Schema Parity Achieved**: `inspect_schema_drift()` returns `schema_drift: false` (`missing_tables: 0`, `missing_columns: 0`, revision `20261207100002`); `0` payroll ORM/migration diffs.
- [x] **Decimal Monetary Precision & Reversal Integrity**: Zero binary floats in payroll arithmetic; `gross - deductions == net` verified down to `1` paise across `10,000`-employee and `8`-tenant concurrent runs.
- [x] **Multi-Tier Load & Memory Targets Met**: `10,000` employees processed in `15.974 s` (`626.017 emp/s`), `8` concurrent tenants (`2,000` emp) in `3.45 s` wall time, peak RSS `568.36 MB`.
- [x] **Backup & Restore Verified**: `pg_dump -Fc` (`4.40 s`, `33.19 MB`) -> `pg_restore` (`29.83 s`) verified with 14/14 table & paise/INR checksum parity.
- [x] **Security & Monitoring Verified**: RBAC (`SUPER_ADMIN` blocked from tenant runs, disabled/revoked user token rejection), CSP/HSTS/XFO/NOSNIFF headers, encrypted PII/bank masking, CSV/NEFT sanitization, `/api/v2/payroll/monitoring/health` & `/health/ready` fail-fast Redis timeouts (`2.597s`).

## B. Mandatory Pre-Deployment Gates (Linux Staging / Operations)

- [ ] **Execute `alembic upgrade head` on Linux Staging PostgreSQL 18 (`base -> 20261207100002`)**: Confirm `btree_gist` extension + leave exclusion constraint (`20261207100000`) succeed without Windows host DLL restrictions.
- [ ] **Take Full Pre-Migration Production Snapshot**: Create verified `pg_dump -Fc` backup of production DB prior to running migrations; verify checksum & backup readability.
- [ ] **Run Live Redis + 2+ Celery Workers Failover Suite in Staging**: Set `PAYROLL_REDIS_TEST_URL`, bring up `deploy/docker-compose.payroll.yml` with Redis auth/TLS & `>=2` workers (`payroll` + `default` queues), and verify `test_live_redis_multiworker_redelivery_when_configured`, worker crash redelivery, and Redis restart recovery.
- [ ] **Record External Independent CA Statutory Sign-Off**: Practising CA reviews [`PAYROLL_STATUTORY_VALIDATION_PACKAGE.md`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/PAYROLL_STATUTORY_VALIDATION_PACKAGE.md), records external approval via `POST /api/v2/payroll/statutory/ca-signoff/external`, clearing `needs_ca_validation_*` flags so `get_gate_status()` returns `release_approved: true`.
- [ ] **Production Environment Configuration Verification**: Confirm `ENVIRONMENT=production`, `USE_CELERY=true`, strong `>=32`-char `SECRET_KEY` and `FIELD_ENCRYPTION_KEY`, `JWT_ALGORITHM=RS256` with valid RSA PEM keys, TLS `rediss://` for `REDIS_URL`/`CELERY_BROKER_URL`/`CELERY_RESULT_BACKEND`, SaaS Razorpay subscription keys preserved cleanly in their billing scope (no RazorpayX salary payout credentials needed), and Prometheus/Alertmanager polling `/health/ready` & `/api/v2/payroll/monitoring/health`.

## C. Automated PSP Salary Disbursements (`NOT APPLICABLE`)

- Removed from product scope (`BANK_FILE` disbursement only). RazorpayX sandbox credentials, payout webhooks, and PSP status sync checks are **not required** for production release.
