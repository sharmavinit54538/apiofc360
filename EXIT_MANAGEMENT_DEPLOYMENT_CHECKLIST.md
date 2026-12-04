# Exit Management Deployment Checklist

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
