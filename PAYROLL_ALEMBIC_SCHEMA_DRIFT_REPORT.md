# OFC360 Payroll Backend — Alembic Migration & Schema Drift Report

- **Repository**: `C:\Users\Dell\OneDrive\Desktop\ofcb\apiofc360` (branch `dev`)
- **Single Alembic Head Verified**: **`20261207100002`** (`test_alembic_single_head.py` passed; `python -m alembic heads` returned `20261207100002 (head)`)
- **Offline SQL Generation Verified**: `alembic upgrade 20261207100000:20261207100002 --sql` -> **`alembic_sql_rc=0`**, `322` SQL lines (`32,518 bytes`), zero DB dependency.

## 1. Migration Closure Implemented (`20261207100002`)

[`alembic/versions/20261207100002_payroll_readiness_and_missing_leave_tables.py`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/alembic/versions/20261207100002_payroll_readiness_and_missing_leave_tables.py) closed the gap between ORM `Base.metadata` and database migrations:

1. Created missing leave policy tables present in ORM models: `employee_leave_policy_assignments` and `employee_leave_policy_history`.
2. Created PSP webhook idempotency ledger table `payout_webhook_events` (`provider`, `provider_event_id`, `event_type`, `batch_id`, `batch_item_id`, `utr`, `amount_paise`, `signature_valid`, `payload_sha256`, `status`, `processing_note`, `received_at`, `processed_at`).
3. Created immutable CA statutory review table `statutory_compliance_signoffs` (`reviewer_name`, `reviewer_qualification`, `reviewer_membership_no`, `reviewer_organization`, `reviewer_email`, `review_date`, `expiry_date`, `jurisdictions`, `scopes`, `rule_versions`, `rule_snapshot_hash`, `official_references`, `certificate_ref`, `evidence_ref`, `scope_limitations`, `status`, `is_external_reviewer`, `submitted_by`, `superseded_by_id`, `invalidation_reason`, `created_at`).
4. Added offline `--sql` mode guards (`context.is_offline_mode()` / `MockConnection`) in `_has_table` and `_has_column` so static SQL review scripts execute cleanly without live DB reflection.
5. Aligned ORM `server_default` clauses on [`payout_webhook_events`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/models/payroll_models.py#L1412-L1414) (`signature_valid`, `status`) and [`statutory_compliance_signoffs`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/models/payroll_compliance.py#L296-L298) (`status`) to eliminate all payroll server-default diffs.

## 2. Reproducible PostgreSQL 18 Verification Scenarios

| Scenario | Database Target | Executed Transition | Outcome | Data Preservation / Finding |
| :--- | :--- | :--- | :--- | :--- |
| **A — Empty DB Fresh `base -> head`** | `payroll_verify_empty_20261207` | `alembic upgrade head` | **Stopped at `20261207100000` (Host Policy Block)** | Upgrades progressed cleanly through `20261206130000`; `20261207100000` stopped cleanly on Windows Application Control blocking `C:/Program Files/PostgreSQL/18/lib/btree_gist.dll`. |
| **B — Existing Pre-Fix DB Upgrade** | `payroll_verify_scenario_b` (cloned from `payroll_verify_fresh_20261205` @ `20261205100000`) | Seeded finalized `PayrollRun` (`15,000,000` gross / `12,345,600` net paise) -> `upgrade 20261206130000` -> `upgrade head` | **`20261206130000` OK (`RC=0`); `head` stopped transactionally at `20261207100000`** | Finalized `PayrollRun` row and paise totals preserved 100% identically (`version_num` safely held at `20261206130000` on rollback). |
| **C — Head Roundtrip (`20261207100001 <-> 20261207100002`)** | `payroll_verify_f0d28ca51a70` | `downgrade 20261207100001` -> `upgrade head` | **PASSED (`RC=0`)** | Zero data loss on existing statutory configs/runs; tables recreated identically. |
| **D — Drift & Parity Inspection** | `payroll_verify_f0d28ca51a70` | `inspect_schema_drift()` + `tests/test_migrations_match_models.py` | **Payroll Parity: 0 Diffs** | `inspect_schema_drift` returned `"revision_match": true`, `"missing_tables": 0`, `"missing_columns": 0`, `"schema_drift": false`. |

## 3. Transparent Global ORM/Migration Diff Breakdown (`test_migrations_match_models.py`)

In Section 7 of [`PAYROLL_FINAL_TEST_RESULTS.txt`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/PAYROLL_FINAL_TEST_RESULTS.txt), `tests/test_migrations_match_models.py` reported **`1 failed` (`25 schema differences`)** across the entire multi-module HRMS metadata. After aligning our 3 new payroll column defaults, **zero** differences exist on any payroll table (`payroll_*`, `payslips`, `compensations`, `payment_batch*`, `payout_webhook_events`, `statutory_*`, `full_and_final*`, `gratuity_*`). All `25` remaining diffs are pre-existing non-payroll metadata/index drift on:

- `applications` (`country`, `state`, `city` server defaults)
- `asset_damage_reports`, `asset_requests`, `asset_returns`
- `branches`, `legal_entities`, `employees`, `managers`, `users` (`ux_single_platform_owner` partial unique index representation)
- `departmental_clearances`, `exit_documents`, `interview_invitations`, `visitors`

## 4. Production Constraint

- Production database `equnixsphere_prod` was never connected to, modified, or stamped during testing.
- Full `alembic upgrade head` (`base -> 20261207100002`) must be executed cleanly once on a Linux PostgreSQL 18 staging/production instance where `btree_gist` is permitted before production rollout.
