# OFC360 Attendance Database & Biometric Migration Report

**Primary Attendance Migration:** `alembic/versions/20261204150000_attendance_security_snapshots_idempotency.py`  
**Parent Revision (`down_revision`):** `20261204140000` (`link_exit_payroll_settlements`)  
**Current Repository Alembic Head:** `20261205100000` (`expand_employee_exit_reason`, stacked cleanly on `20261204150000` — single linear head verified).  
**Biometric Key Rotation & Audit CLI:** `scripts/migrate_biometric_encryption.py`

---

## 1. Schema Changes in `20261204150000_attendance_security_snapshots_idempotency.py`

All DDL operations are guard-checked (`_has_table`, `_has_column`, `_has_index`) for safe idempotent re-execution and clean downgrades.

### A. `attendances` Shift Snapshot Columns (A18)
- Added nullable columns on `attendances`:
  - `scheduled_break_minutes INTEGER NULL`
  - `scheduled_net_hours DOUBLE PRECISION NULL` (`sa.Float()`)
- **Purpose:** Persists scheduled break minutes and net expected hours at check-in so check-out (`_resolve_checkout_shift`) and overtime calculations never confuse actual `break_duration` with scheduled shift breaks.

### B. `attendance_verification_challenges` Table (A14)
- **Columns:** `id UUID PK`, `company_id UUID FK(companies.id ON DELETE CASCADE) NOT NULL`, `user_id UUID FK(users.id ON DELETE CASCADE) NOT NULL`, `employee_id UUID FK(employees.id ON DELETE CASCADE) NOT NULL`, `operation VARCHAR(32) NOT NULL`, `token_hash VARCHAR(64) NOT NULL`, `nonce VARCHAR(64) NOT NULL`, `expires_at TIMESTAMPTZ NOT NULL`, `consumed_at TIMESTAMPTZ NULL`, `attendance_id UUID FK(attendances.id ON DELETE SET NULL) NULL`, `request_ip VARCHAR(45) NULL`, `user_agent VARCHAR(255) NULL`, `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`.
- **Unique Constraint:** `uq_att_challenge_token_hash (token_hash)`
- **Index:** `ix_att_challenge_scope (company_id, employee_id, operation, expires_at)`

### C. `attendance_idempotency_records` Table (A21)
- **Columns:** `id UUID PK`, `company_id UUID FK(companies.id ON DELETE CASCADE) NOT NULL`, `employee_id UUID FK(employees.id ON DELETE CASCADE) NOT NULL`, `operation VARCHAR(32) NOT NULL`, `idempotency_key VARCHAR(128) NOT NULL`, `request_hash VARCHAR(64) NOT NULL`, `status VARCHAR(20) NOT NULL DEFAULT 'PROCESSING'`, `attendance_id UUID NULL`, `status_code INTEGER NOT NULL DEFAULT 200`, `response_json JSONB NULL`, `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`, `updated_at TIMESTAMPTZ NOT NULL DEFAULT now()`, `expires_at TIMESTAMPTZ NOT NULL`.
- **Unique Constraint:** `uq_att_idempotency_scope_key (company_id, employee_id, operation, idempotency_key)`
- **Index:** `ix_att_idempotency_expires (expires_at)`

### D. Clean Downgrade Path
- `downgrade()` drops `ix_att_idempotency_expires` + `attendance_idempotency_records`, `ix_att_challenge_scope` + `attendance_verification_challenges`, and columns `scheduled_net_hours`, `scheduled_break_minutes` on `attendances`.

---

## 2. Isolated PostgreSQL 18 Migration Verification

Verified via `tests/test_alembic_single_head.py` (**4/4 passed**) and `tests/test_attendance_postgres_concurrency_and_migrations.py::test_alembic_single_head_and_upgrade_downgrade_roundtrip` (**passed**):
1. Verified single linear head (`alembic heads` returns 1 head, `20261205100000`, with `20261204150000` in linear chain above `20261204140000`).
2. Executed `alembic upgrade head` against a blank disposable PG18 cluster; inspected `attendances` columns, `attendance_verification_challenges`, `attendance_idempotency_records`, `uq_att_challenge_token_hash`, and `uq_att_idempotency_scope_key`.
3. Executed `alembic downgrade 20261204140000`; verified clean removal of both tables and both columns on `attendances`.
4. Executed `alembic upgrade head` again to confirm clean re-upgrade.

*(Note: Host local `.env` / `equnixsphere_prod` database was intentionally left untouched.)*

---

## 3. Biometric Key Rotation & `profile_photo_url` Audit CLI (`scripts/migrate_biometric_encryption.py`)

- **Usage:**
  - `python scripts/migrate_biometric_encryption.py --dry-run` (inspects & verifies decryption round-trips without mutating rows; flags `biometric/` / `face_attendance/` rows in `employees.profile_photo_url`)
  - `python scripts/migrate_biometric_encryption.py --apply` (re-encrypts legacy embeddings to active `BIOMETRIC_ENCRYPTION_KEY` after verifying round-trip)
- **Exit Codes:** `0` on clean run, `1` if any `decrypt_errors` occur, `2` if `BIOMETRIC_ENCRYPTION_KEY` is missing/invalid (fail closed).
- **Verified:** CLI `--help` + subprocess `--dry-run` -> `--apply` -> post-apply `--dry-run` (`already_current=1, migrated=0`) all passed in `test_a09_a19_migration_script_cli_dry_run_and_apply` against isolated PG18.
