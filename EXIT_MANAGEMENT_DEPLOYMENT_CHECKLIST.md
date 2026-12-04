# Exit Management Deployment Checklist

## Completed in disposable validation

- [x] Focused Exit suite: 46 passed.
- [x] Auth lifecycle fixture regression: 7 passed.
- [x] Payroll FnF/gratuity and PostgreSQL concurrency: 14 passed.
- [x] Asset release security: 12 passed; comprehensive asset run included 41 passing cases.
- [x] Single Alembic head `20261204150000`; prepared clean and upgrade databases advanced successfully.
- [x] Python compilation of changed backend and test modules.
- [x] No production database, production assets/documents, payment rail, or deployment used.

## Required before release approval

- [ ] Record final document preview/management suite after synthetic account fixture and temp-directory permission fixes.
- [ ] Integrate and verify the frontend; this checkout has no frontend source, so run frontend typecheck/build and browser end-to-end workflow in the frontend repository.
- [ ] Review migration against actual deployed revision and confirm no duplicate historical V2 settlements per exit; the migration intentionally stops if duplicates exist.
- [ ] Validate tenant-specific Payroll V2 permission grants and finance maker-checker configuration.
- [ ] Run approved staging smoke tests for effective-date employee deactivation, refresh/access token enforcement, attendance/payroll eligibility, audit history, and generated document access.
- [ ] Review and approve deployment/rollback plan through the normal release process.

Backend test details: [EXIT_MANAGEMENT_TEST_RESULTS.md](EXIT_MANAGEMENT_TEST_RESULTS.md). Migration evidence: [EXIT_DATABASE_MIGRATION_VALIDATION.md](EXIT_DATABASE_MIGRATION_VALIDATION.md). Current gates: [EXIT_RELEASE_BLOCKERS.md](EXIT_RELEASE_BLOCKERS.md).

No deployment was initiated. Do not mark the overall module production ready while the document rerun and frontend integration/E2E/build remain outstanding.
