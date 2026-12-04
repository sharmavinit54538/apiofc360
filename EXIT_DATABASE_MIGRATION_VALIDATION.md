# Exit Management Database Migration Validation

## Migration graph

Current Alembic graph has one head: `20261204150000`. Added migration chain:

- `20261204130000`: merges leave and payroll heads without schema mutation.
- `20261204140000`: links Exit legacy FnF projection to Payroll V2 settlements and adds uniqueness protection; refuses unsafe historical duplicate links.
- `20261204150000`: adds missing attendance scheduled-break/net-hours snapshots and attendance verification/idempotency tables using inspector-guarded additions.

## Disposable PostgreSQL evidence

On the dedicated local verification cluster (`127.0.0.1:55442`), databases `asset_verify_exit_release_clean`, `asset_verify_exit_release_upgrade`, `asset_verify_exit_release_assets`, and `asset_verify_exit_release_documents` were each at `20261204140000`; `alembic upgrade head` succeeded for all four, applying `20261204150000`. Earlier validation had installed all migrations from baseline on a new isolated database and upgraded a second isolated database from `20261204100001` through head. This verifies clean-baseline and supported-upgrade paths without stamping.

The linked Payroll V2 migration and attendance columns were exercised by the isolated FnF/gratuity/concurrency run: 14 passed. In particular the prior ORM failure for missing `attendances.scheduled_break_minutes` is resolved.

## Production safeguards

No production or shared DB was accessed or modified. The migration is not deployed. Before production rollout, inspect deployed revision and historical FnF duplicates; if duplicate V2 `exit_id` records exist, stop and obtain an authorized reconciliation plan. Do not stamp or delete financial history to bypass the migration guard.
