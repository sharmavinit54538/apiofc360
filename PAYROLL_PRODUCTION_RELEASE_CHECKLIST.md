# OFC360 Payroll Production Release Checklist

## Verification Addendum — 2026-12-05

**Current verdict: BACKEND RELEASE BLOCKED.** Focused payroll tests and the corrected 10k synthetic PostgreSQL benchmark passed. Production release approval is held because global schema parity remains nonzero (19 non-payroll differences), global OpenAPI document generation is blocked by four wellness route annotations, independent statutory legal verification is incomplete, Redis-backed Celery worker integration was not available/verified, and frontend integration is unavailable. Do not run production migrations, deploy, or initiate salary payments from this verification. Before release: resolve/accept the non-payroll schema gate at the appropriate owner, fix wellness OpenAPI references, verify applicable statutory rules against current authoritative law, execute Redis/PostgreSQL/Celery delivery and recovery checks, and complete frontend contract integration plus payment-provider sandbox reconciliation. Use a verified backup, run the head migration in the deployment window, validate API and worker readiness, and retain a rollback path using a tested database restore; do not downgrade across the new reason-width migration when values exceed 100 characters.

> **Overall Verdict**: **Backend GO (All P-01..P-13 Backend Remediations Verified)** | **Full-Stack Release NO-GO until P-13 Frontend Repository is Remediated & Verified (`BLOCKED`)**

---

## 1. Pre-Deployment Backend & Schema Gates (VERIFIED IN WORKSPACE)

- [x] **P-01 False Payment Prevention**: Verified manual bank UTR/reference, evidence notes/URL, exact paise reconciliation, partial/failed handling, `Idempotency-Key`, duplicate payout prevention, and immutable `payroll_payment_transactions` ledger implemented & tested.
- [x] **P-02 State Machine & V1/V2 Parity**: Centralized `PayrollRunStateMachine`, `PayCycleStateMachine`, and `FnFStateMachine` enforced across V1 and V2 APIs; direct approval/finalization bypasses removed; `REJECTED`/`FAILED -> VALIDATED` transition fixed; finalized immutability tested under concurrent PostgreSQL claims & `SIGKILL` crash recovery.
- [x] **P-03 Granular RBAC & Tenant/IDOR Security**: 15 granular payroll permissions active across V1, V2, and Exit routes; Super Admin blocked from tenant payroll (`403`) and scoped to redacted `/platform/metrics`; `it_admin`, `manager`, `employee`, `finance_admin` boundaries verified.
- [x] **P-04 & P-05 Full & Final Settlement**: Dual-control maker-checker approval, mandatory payment reference + bank UTR confirmation, exit-month salary double-pay prevention, prorated salary, leave encashment, gratuity, notice, loan/advance, asset, and statutory calculations verified.
- [x] **P-06..P-10 Engine Accuracy & Compliance**: `APPROVED`-only unlocked variable inputs, itemized `Payslip.bonus` + `other_allowances_total` reconciliation, date-aware eligibility, scheduled future revisions & mid-month split calculation, bulk attendance/leave integration with `load_only(...)` projections, and integer-paise statutory engines verified.
- [x] **P-11 Payslip Security**: Draft payslip block for unfinalized official requests, `PayslipDocument` versioning + SHA-256 + HMAC verification tokens, `Cache-Control: private, no-store` & `X-Content-Type-Options: nosniff` headers verified.
- [x] **P-12 Scale & Database Schema**: O(1) bulk preloading (`53..98` SQL queries across `10..10,000` employees; `7.77s` at 10k scale); composite indexes and idempotent Alembic migration `20261204120000` verified in roundtrip downgrade/upgrade through `20261204140000` (`SCHEMA_DIFFS = []` across 78 payroll/exit tables); subsequent concurrent attendance head `20261204150000` verified as single Alembic head via `test_alembic_single_head.py`.
- [x] **Static Analysis & Backend Suites**: `ruff check --select F821,F822,E9` passed (`0` errors); `177 / 177` verified payroll/FnF/statutory/RBAC/concurrency/crash-recovery tests passed after final edits (`123` SQLite + `35` PG + `10` PG crash-recovery + `9` PG PF ECR).
- [x] **Environment Hygiene**: Disposable verification DB `payroll_verify_remediation` dropped cleanly; production DB `.env` (`equnixsphere_prod`) untouched.

---

## 2. Production Cutover Procedure (Backend & PostgreSQL)

1. **Pre-Flight Backup**:
   - Execute full logical + snapshot backup of `equnixsphere_prod` before any migration.
   - Verify backup restore checksum in staging.
2. **Pre-Migration Data Audit**:
   - Confirm no duplicate `exit_id` rows exist in `full_and_final_settlements` (`SELECT exit_id, count(*) FROM full_and_final_settlements WHERE exit_id IS NOT NULL GROUP BY exit_id HAVING count(*) > 1;`), as revision `20261204140000` intentionally aborts rather than auto-deleting financial duplicates.
   - Confirm no active payroll run (`status = 'PROCESSING'`) is mid-flight during deploy window.
3. **Database Migration**:
   - Verify single head: `alembic heads` outputs `20261204150000`.
   - Apply migrations: `alembic upgrade 20261204150000`.
   - Verify `alembic current` shows `20261204150000 (head)` and `user_role` contains `org_owner`, `payroll_admin`, `finance_admin`.
4. **Role & Claim Provisioning Verification**:
   - Ensure tenant Owner / Payroll Admin / Finance Admin / HR Admin JWT issuers populate canonical `role` values (`org_owner`, `payroll_admin`, `finance_admin`, `hr_admin`) and/or explicit granular `permissions` claims (`payroll.*`).
   - Confirm at least two distinct authorized users exist per paying tenant (e.g., `payroll_admin` maker + `finance_admin`/`org_owner` checker) so dual-control maker-checker approvals and bank reconciliations can complete cleanly.
5. **Post-Deploy Smoke Checks**:
   - `GET /api/v2/payroll/me/permissions` returns role capabilities accurately (`200`).
   - `GET /api/v2/payroll/runs` as `super_admin` returns `403`; `GET /api/v2/payroll/platform/metrics` returns `200` with count-only metrics.
   - Draft payroll `/approve` and `/finalize` return `409`.
   - Empty `{}` `/mark-paid` returns `409` / `422` (never marks PAID without UTR + evidence).

---

## 3. Open Blockers Before Full Frontend + Backend Production Cutover

- [ ] **`BLOCKED` — P-13 Frontend React / TanStack Start Remediation**:
  - Frontend repo not present in this workspace (`c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360` contains FastAPI backend only).
  - Remaining frontend work once UI repo is available:
    - Gate action buttons (Validate, Calculate, Review, Approve, Finalize, Mark Paid, FnF Approve/Confirm Payment, Exception Queue resolve) using `GET /api/v2/payroll/me/permissions`.
    - Replace false "Payment Successful" alerts on HTTP 200 with real `PARTIALLY_PAID` / `PAID` / UTR reconciliation status and mandatory UTR + evidence modal.
    - Wire Validation Exception Queue & Resolution UI to `/api/v2/payroll/runs/{runId}/exceptions` and `/exceptions/{exceptionId}/resolve`.
    - Run frontend verification gates (`tsc`, `eslint`, `vitest`, `vite build`).
- [ ] **Cleanup of Adjacent Mock Test Suite**:
  - Update mock fixtures in [`app/tests/test_exit_management.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/tests/test_exit_management.py) (`MockFnfSettlement.payroll_settlement_id` and async mock return value) for the `6` pre-existing mock failures introduced by concurrent `exit_service.py` changes (`46/52` pass currently; real-DB exit/FnF suites already pass 100%).
- [ ] **Non-Payroll Metadata Alignment**:
  - Address remaining pre-existing non-payroll metadata/index diffs flagged by global `tests/test_migrations_match_models.py` (`applications`, `asset_damage_reports`, `employees` indexes, `interview_invitations`, `visitors`, `ix_variable_inputs_company_period_status`, `fnf_settlements` index naming) in a dedicated cleanup migration.
