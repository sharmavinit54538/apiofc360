# OFC360 Payroll Database Migration Report

## Verification Addendum — 2026-12-05

Current Alembic head: **`20261205100000`** (single head). Historical database upgrade, clean database fresh upgrade, downgrade to `20261204150000`, and upgrade back to head succeeded on the isolated PostgreSQL 18 cluster. New revision `alembic/versions/20261205100000_expand_employee_exit_reason.py` expands `employee_exits.reason` to 500 characters with guarded upgrade and data-preserving downgrade checks. Payroll/exit ORM index metadata now matches deployed indexes. Payroll-dependent parity differences were resolved. A full application parity run still has **19 non-payroll differences** in applications, assets, branches, employees, legal entities, interview invitations, managers, users, and visitors; those remain outside payroll scope and the global parity gate is not green. No production migration was executed.

> **Primary Remediation Revision**: [`20261204120000_remediate_payroll_lifecycle_and_security.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/alembic/versions/20261204120000_remediate_payroll_lifecycle_and_security.py)  
> **Active Single Alembic Head (Workspace)**: `20261204150000` (verified by [`test_alembic_single_head.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_alembic_single_head.py), `4 passed`).  
> **Safety Note**: **NEVER** applied directly to production `equnixsphere_prod`; upgrade, downgrade roundtrip, and schema diffs (`20261204120000` -> `20261204130000` -> `20261204140000`) were executed and verified against disposable PostgreSQL 18 database `payroll_verify_remediation` (subsequently dropped cleanly). Concurrent revision `20261204150000` arrived afterward and was verified as the sole Alembic head by `test_alembic_single_head.py`.

---

## 1. Alembic Revision Chain Around Payroll Remediation

| Revision ID | File | Parent(s) | Purpose |
| :--- | :--- | :--- | :--- |
| `20261204100000` | [`20261204100000_add_duration_fields_to_leave_requests.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/alembic/versions/20261204100000_add_duration_fields_to_leave_requests.py) | Prior branch head | Leave request duration fields |
| `c9d2e3f4a5b6` | [`c9d2e3f4a5b6_harden_announcements_module.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/alembic/versions/c9d2e3f4a5b6_harden_announcements_module.py) | Announcements head | Announcements module hardening |
| **`20261204120000`** | [`20261204120000_remediate_payroll_lifecycle_and_security.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/alembic/versions/20261204120000_remediate_payroll_lifecycle_and_security.py) | `("20261204100000", "c9d2e3f4a5b6")` | **Merges dual heads & applies P-01..P-12 payroll lifecycle, RBAC roles, payment ledger, exceptions & indexes** |
| `20261204100001` | [`20261204100001_add_leave_attachments_table.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/alembic/versions/20261204100001_add_leave_attachments_table.py) | `20261204100000` | Concurrent `leave_attachments` table |
| `20261204130000` | [`20261204130000_merge_leave_and_payroll_heads.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/alembic/versions/20261204130000_merge_leave_and_payroll_heads.py) | `("20261204100001", "20261204120000")` | Graph-only merge of leave attachment & payroll branches |
| `20261204140000` | [`20261204140000_link_exit_payroll_settlements.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/alembic/versions/20261204140000_link_exit_payroll_settlements.py) | `20261204130000` | Links legacy `fnf_settlements` projection (`payroll_settlement_id`) to `full_and_final_settlements` |
| `20261204150000` | [`20261204150000_attendance_security_snapshots_idempotency.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/alembic/versions/20261204150000_attendance_security_snapshots_idempotency.py) | `20261204140000` | Concurrent attendance shift snapshots & challenge/idempotency tables (**current single head**) |

---

## 2. Schema Changes in `20261204120000`

### PostgreSQL Enum Expansion
- Adds `org_owner`, `payroll_admin`, and `finance_admin` to PostgreSQL enum `user_role` via idempotent `ALTER TYPE user_role ADD VALUE IF NOT EXISTS ...` inside `autocommit_block()` when needed. Verified all **21 values** present in PG `pg_enum`:
  `super_admin`, `hr_admin`, `manager`, `employee`, `executive`, `it_admin`, `intern`, `admin`, `company_admin`, `hr_manager`, `ceo`, `cto`, `cfo`, `coo`, `cmo`, `clo`, `ciso`, `cio`, `org_owner`, `payroll_admin`, `finance_admin`.

### New Tables
1. **`payroll_payment_transactions`** ([`PayrollPaymentTransaction`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/models/payroll_models.py#L964-L1060)):
   - Immutable disbursement & reconciliation audit ledger (`entity_type`, `run_id`, `payslip_id`, `fnf_id`, `employee_id`, `payment_batch_id`, `bank_account_id`, `payment_mode`, `idempotency_key`, `expected_amount_paise`, `paid_amount_paise`, `transaction_reference`, `utr_number`, `evidence_url`, `evidence_notes`, `status`, `failure_reason`, `attempt_number`, `is_immutable`, `initiated_by/at`, `reconciled_by/at`, `payment_date`, `metadata_json`).
   - 8 FK constraints using PG `<=63`-char identifier limits (e.g., `fk_ppt_fnf_id_fnf`, `fk_ppt_batch_id_payment_batches`).
   - Indexes: `ix_ppt_company_run`, `ix_ppt_company_fnf`, `ix_ppt_company_employee`, `ix_ppt_company_status`.
   - Partial unique indexes:
     - `uq_ppt_company_idempotency_key` (`WHERE idempotency_key IS NOT NULL`)
     - `uq_ppt_company_tx_ref` (`WHERE transaction_reference IS NOT NULL AND status IN ('VERIFIED', 'PAID')`)
2. **`payroll_validation_exceptions`** ([`PayrollValidationException`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/models/payroll_models.py#L1062-L1140)):
   - Persisted run exception review/resolution queue (`company_id`, `run_id`, `period_id`, `employee_id`, `code`, `severity`, `category`, `message`, `details_json`, `status`, `resolved_by`, `resolved_at`, `resolution_note`).
   - Indexes: `ix_pve_company_run`, `ix_pve_company_severity_status`, `ix_pve_employee`.

### Altered Tables & Columns
- **`statutory_compliance_configs`**: added `require_attendance_for_payroll` (`Boolean`, `NOT NULL`, server default `true`); added PostgreSQL server default `''` on `company_name`, `bank_name`, `bank_ifsc`.
- **`payroll_run_employees`**: added JSON snapshot columns `attendance_snapshot`, `applied_inputs_snapshot`, `compensation_snapshot`.
- **`compensations`**: added `effective_to` (`Date`), `version_number` (`Integer`, server default `1`), `revision_id` (`UUID`); created index `ix_compensations_company_emp_eff`.
- **`compensation_revisions`**: added `created_by` (`UUID`) + FK `fk_compensation_revisions_created_by_users`.
- **`full_and_final_settlements`**: added 14 columns (`gross_earnings_paise`, `total_deductions_paise`, `paid_amount_paise`, `payment_status`, `payment_reference`, `payment_utr`, `payment_evidence`, `payment_date`, `reviewed_by`, `reviewed_at`, `payment_initiated_by`, `payment_initiated_at`, `payment_confirmed_by`, `payment_confirmed_at`), 3 user FKs, and index `ix_fnf_company_status`.

### Composite Performance Indexes (P-12)
- `ix_payroll_runs_company_period` on `payroll_runs (company_id, period_year, period_month)`
- `ix_payroll_runs_company_status` on `payroll_runs (company_id, status)`
- `ix_payslips_company_run_payment` on `payslips (company_id, payroll_run_id, payment_status)`
- `ix_variable_inputs_company_period_status` on `variable_inputs (company_id, period_id, status)`
- `ix_compensations_company_emp_eff` on `compensations (company_id, employee_id, effective_date)`
- `ix_fnf_company_status` on `full_and_final_settlements (company_id, status)`

*(Plus ORM composite index definitions synchronized in [`app/models/payroll.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/models/payroll.py) and [`app/models/payroll_models.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/models/payroll_models.py).)*

---

## 3. Reversibility & Schema Parity Verification (`payroll_verify_remediation`)

1. **Idempotent Helpers**: All DDL operations use `alembic/helpers.py` (`safe_add_column`, `safe_create_index`, `safe_drop_column`, `safe_drop_index`, `safe_drop_table`, `table_exists`, `constraint_exists`), making upgrades/downgrades safe even if columns/indexes already exist partially.
2. **Roundtrip Downgrade / Upgrade Test (`task-1936`)**:
   - Downgraded cleanly from `20261204140000 -> 20261204130000 -> 20261204100001 + 20261204120000 -> 20261204100000 + c9d2e3f4a5b6`.
   - Re-upgraded cleanly back to `20261204140000 (head)`.
   - Verified post-roundtrip schema diff across all 10 primary payroll tables: `missing_cols=[]`, `extra_cols=[]`, `missing_idxs=[]` for every table.
   - Verified across **all 78 payroll and exit ORM tables**: `SCHEMA_DIFFS = []`.
   - Note on PG enum labels: PostgreSQL cannot drop individual ENUM values in-place on `downgrade()` without recreating the type, so `org_owner`, `payroll_admin`, and `finance_admin` remain safely in `user_role` on downgrade (documented in [`20261204120000`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/alembic/versions/20261204120000_remediate_payroll_lifecycle_and_security.py#L344-L345)).
3. **Production Deployment Command Sequence**:
   1. Take a full PostgreSQL snapshot (`pg_dump`) of `equnixsphere_prod`.
   2. Verify current revision: `alembic current` and confirm single target head: `alembic heads` (`20261204150000`).
   3. Run `alembic upgrade 20261204150000` during maintenance window (note: if running `20261204140000` on existing production data, check `full_and_final_settlements` has no duplicate `exit_id` rows first, as `20261204140000` intentionally fails fast on duplicates rather than deleting financial records).
