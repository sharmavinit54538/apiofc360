# Exit Management Backend Fix Report

## Implemented

- Fixed migration graph drift with a merge revision and a single head; linked Exit FnF to Payroll V2 using guarded uniqueness constraints and non-destructive historical conflict handling.
- Exit FnF now asks Payroll V2 to calculate authoritative amounts, writes a compatibility projection transactionally, and synchronizes approval/finalization/payment state from the linked V2 settlement.
- Payment reconciliation requires reference and UTR, rejects future dates and duplicates, validates the approved amount, uses row/advisory locking, and records reconciliation only.
- Workflow transitions now persist through the state machine and audit trail. Effective-date access revocation is independent of optional KT/asset/clearance and outstanding FnF tasks; employee/user/manager status, refresh tokens, access token state and caches are handled without deleting history.
- Auth lifecycle fixtures now use unique synthetic identities and pass.
- Added missing attendance snapshot/schema migration required by Payroll V2 database execution.
- Fixed asset request fulfillment async lazy-load (`MissingGreenlet`) with an explicit scoped async query. Kept Super Admin denied from tenant inventory writes and corrected the conflicting test expectation.
- Document fixture now explicitly creates an active verified account; final integration rerun pending.

## Verified

- Exit: 46 passed.
- Auth lifecycle: 7 passed.
- Payroll FnF/gratuity + PostgreSQL concurrency: 14 passed.
- Asset security: 12 passed; comprehensive asset suite had 41 passes in its initial combined run.
- Migration upgrade to `20261204150000`: successful on four isolated DBs; clean-baseline/upgrade-from-supported-revision paths also validated.
- Python compilation: passed.

The document integration run and frontend/end-to-end gates remain release blockers. No frontend source exists in this checkout; no production database or payment rail was used; no deployment occurred. See [EXIT_RELEASE_BLOCKERS.md](EXIT_RELEASE_BLOCKERS.md), [EXIT_MANAGEMENT_TEST_RESULTS.md](EXIT_MANAGEMENT_TEST_RESULTS.md), and [EXIT_DATABASE_MIGRATION_VALIDATION.md](EXIT_DATABASE_MIGRATION_VALIDATION.md).
