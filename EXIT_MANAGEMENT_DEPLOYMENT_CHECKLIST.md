# Exit Management Deployment Checklist

## Revalidation update — 2026-12-04

- [x] Rerun focused exit suite after fixes — 46 passed.
- [x] Compile changed Python API/service/repository/test modules.
- [ ] Resolve test DB migration drift (`compensations.effective_to`; two Alembic heads observed) and rerun payroll/FnF DB integration.
- [ ] Regenerate unique phone numbers in auth lifecycle fixtures and rerun those tests.
- [ ] Run asset/document regression suites using the documented disposable asset verification runner.
- [ ] Enable the supported Postgres concurrency runner and rerun the skipped concurrency checks.
- [ ] Add frontend implementation and UI/API end-to-end verification; no frontend source was present in this checkout.
- [ ] Resolve workflow stage advancement and define the legacy-exit-FnF to payroll-v2 settlement ID/linkage contract.
- [ ] Confirm legal/business policy for completion's paid-FnF prerequisite and asset return statuses before release.

The related integration batch currently reports 8 failed, 5 passed, 8 skipped, 15 errors. No deployment or production DB mutation was performed. Release remains unapproved until the unchecked validation and workflow items are resolved.

Deployment is not approved by this report. Complete before release:

- [ ] Review app/api/exits.py, app/services/exit_service.py, and app/repositories/exit_repository.py changes.
- [ ] Resolve all six exit-suite failures and rerun the suite.
- [ ] Add database-backed synthetic tenant A/B tests for read, write, approval, FnF, payment reconciliation, and document access.
- [ ] Test missing, malformed, mismatched tenant claims and Super Admin on every route.
- [ ] Narrow route access to least-privilege roles; resolve IT Admin access and HR manager-approval behavior.
- [ ] Validate settlement calculations against payroll, attendance, leave, and statutory configuration using synthetic data.
- [ ] Test payment references/UTRs, maker-checker, reconciliation evidence, uniqueness, and concurrent retries.
- [ ] Verify employee deactivation, access-token policy, refresh-token revocation, and auth cache invalidation in isolation.
- [ ] Review frontend API paths, payloads/types, mock data, error handling, and query invalidation in the frontend repository.
- [ ] Verify document generation, tenant-safe preview/download, and persisted files.
- [ ] Run backend imports, full tests, frontend type/lint/build, migration validation, and API contract tests.
- [ ] Check deployed migration state and backup/rollback readiness. No migration was created here.
- [ ] Deploy only through the established release process after review. No deployment was performed.
