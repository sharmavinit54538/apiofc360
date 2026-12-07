# OFC360 Payroll Backend — Final Pending Items & External Blockers

- **Repository**: `C:\Users\Dell\OneDrive\Desktop\ofcb\apiofc360` (branch `dev`)
- **Product Policy**: **Bank-File-Based Salary Disbursement Only** (`Automated Direct PSP Salary Payout` is **`NOT APPLICABLE`**).
- **Out of Scope**: Frontend UI, React, TypeScript, TanStack Start, and browser workflows are explicitly **OUT OF SCOPE** for this backend closure report.

Only genuinely unclosed external infrastructure, regulatory sign-off, and non-blocking cleanup items are listed below:

## 1. Mandatory External / Staging Release Blockers (Before Production Go-Live)

1. **Linux Staging PostgreSQL `btree_gist` Migration Verification (Task 05 / Task 04)**
   - **Blocker**: Windows Application Control on the development workstation blocks native `btree_gist.dll`, halting empty-DB `alembic upgrade head` at `20261207100000_leave_occupancy_exclusion.py`.
   - **Required Action**: Run `alembic upgrade head` from `base -> 20261207100002` against a clean Linux staging PostgreSQL 18 instance and confirm exclusion constraints (`uq_leave_occupancy` / `btree_gist`) install without error.
2. **Live Multi-Worker Redis + Celery Failure/Failover Test (Task 01)**
   - **Blocker**: Redis Server, Memurai, Docker, and WSL2 are unavailable on this Windows host; `test_live_redis_multiworker_redelivery_when_configured` was skipped (`PAYROLL_REDIS_TEST_URL` unset), and `payroll_celery_local_smoke.py` used a non-production Kombu SQLite broker with `--pool=solo`.
   - **Required Action**: Execute `deploy/docker-compose.payroll.yml` in Linux staging with live Redis (`TLS`/auth enabled), 2+ Celery worker containers, and `PAYROLL_REDIS_TEST_URL` set to verify live `SIGKILL` redelivery, Redis restart reconnect, and `visibility_timeout` recovery end-to-end.
3. **Written Independent CA / Legal Statutory Approval (Task 06 / Task 07)**
   - **Blocker**: External practising Chartered Accountant / Indian labour-law sign-off has not been performed or recorded.
   - **Required Action**: Have an independent reviewer inspect [`PAYROLL_STATUTORY_VALIDATION_PACKAGE.md`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/PAYROLL_STATUTORY_VALIDATION_PACKAGE.md) and primary gazettes, then record approval via `POST /api/v2/payroll/statutory/ca-signoff/external` to clear `needs_ca_validation_*` flags and satisfy `StatutoryCaSignoffService.get_gate_status()`.

## 2. Retired / Not Applicable Under Bank-File-Only Policy

- **Automated PSP / RazorpayX Salary Disbursement & Webhooks (`NOT APPLICABLE`)**:
  - Direct PSP disbursement endpoints (`/dispatch-psp`, `/sync-psp-status`) are retired (`HTTP 410 Gone`), unauthenticated payroll webhook ingestion is removed (`404 Not Found`), and `RazorpayXPayoutAdapter` + `RAZORPAYX_*` requirements are removed from active payroll scope. No PSP sandbox credentials or webhook verification apply to payroll release readiness.
  - Note: OFC360 SaaS subscription billing (`app/api/payments.py` & `app/services/razorpay_service.py`) remains completely preserved and verified independently.

## 3. Non-Blocking Tech Debt & Optional Cleanups

1. **Pre-Phase-1 Legacy Unit Suites Modernization (Section 4B)**
   - `5` legacy pre-Phase-1 suites (`test_payroll_repaired_modules.py`, `test_payroll_phases_1_and_2.py`, `test_payroll_full_suite.py`, `test_payroll_remediation_comprehensive.py`, `test_fnf_and_gratuity.py`) have `15` stale test assertions that fail under newer fail-closed statutory (KA/MH PT, verified statutory config) and financial source registry rules.
   - Covered functionally by the `21` modern post-hardening suites (`Section 4A`) and `25` PG integration suites (`Sections 6A+6B`). Update those 5 legacy test files when modernizing legacy fixtures.
2. **25 Pre-Existing Non-Payroll Schema Diffs (`test_migrations_match_models.py`)**
   - `0` payroll table diffs remain; `25` unrelated server-default/index representation diffs exist across `applications`, `asset_*`, `branches`, `legal_entities`, `employees`, `managers`, `users`, `exit_*`, `departmental_clearances`, `interview_invitations`, `visitors`. Resolve in a dedicated non-payroll HRMS schema cleanup PR.
3. **188 Pre-Existing Non-Payroll Ruff Lint Findings**
   - Payroll production modules (`0` errors) and payroll tests (`0` syntax/undefined-name errors) are clean; `188` unrelated findings exist in other HRMS modules (e.g., `app/agents/asset_agent.py`, `app/workers/resume_tasks.py`).
4. **Operational Infrastructure Wiring (Tasks 11 & 12)**
   - Wire production Prometheus/PagerDuty/Slack alerts to `/api/v2/payroll/monitoring/health` & `/health/ready` JSON metrics and enable scheduled automated `pg_dump` / WAL archiving + quarterly restore drills.
