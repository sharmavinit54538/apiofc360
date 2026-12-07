# OFC360 Payroll Backup, Disaster Recovery & Deployment Safety Report (Task 12)

- **Repository**: `C:\Users\Dell\OneDrive\Desktop\ofcb\apiofc360` (branch `dev`)
- **Verification Target**: Isolated disposable PostgreSQL 18 cluster (`127.0.0.1:55441`, `payroll_verify_f0d28ca51a70`, Alembic head `20261207100002`)
- **Production Safety**: Production database `equnixsphere_prod` was NEVER modified, dumped, or restored during this verification.

## 1. Real `pg_dump` & `pg_restore` Rehearsal Timing

| Operation | Command / Target | Exit Code | Duration | Size / Scope |
| :--- | :--- | :---: | :---: | :--- |
| **Logical Custom-Format Dump** | `pg_dump.exe -h 127.0.0.1 -p 55441 -U payroll_verify_admin -Fc -f scratch\payroll-verification-20261115\payroll_backup_20261207.dump payroll_verify_f0d28ca51a70` | `0` | **`4,400 ms` (`4.40 s`)** | **`33,187,554 bytes`** (`~31.65 MiB`), 417 public tables |
| **Target DB Creation** | `CREATE DATABASE payroll_verify_restored_20261207 OWNER payroll_verify_runner` | `0` | `< 1 s` | Clean empty restore target |
| **Full Restore Execution** | `pg_restore.exe -h 127.0.0.1 -p 55441 -U payroll_verify_admin -d payroll_verify_restored_20261207 --no-owner --role=payroll_verify_runner ...dump` | `0` | **`29,826 ms` (`29.83 s`)** | Full schema, indexes, constraints, and synthetic tenant/payroll rows |
| **Temporary Target Cleanup** | `DROP DATABASE IF EXISTS payroll_verify_restored_20261207` | `0` | `< 1 s` | Restored temp DB cleanly removed after checksum audit |

## 2. Exact Source-vs-Restored Row Counts & Financial Checksums (`BACKUP_RESTORE_PARITY_OK`)

Executed directly via `asyncpg` against both `payroll_verify_f0d28ca51a70` (source) and `payroll_verify_restored_20261207` (restored):

| Verification Metric | Query / Aggregate Verified | Source & Restored Result (100% Match) | Variance |
| :--- | :--- | :--- | :---: |
| **`alembic_version`** | `array_agg(version_num ORDER BY version_num)` | `{20261207100002}` | `0` |
| **Public Tables** | `information_schema.tables` (`table_schema='public'`) | `417` | `0` |
| **`companies`** | `count(*)` | `797` | `0` |
| **`employees`** | `count(*)` | `30,121` | `0` |
| **`compensations`** | `count(*) \| sum(ctc_annual_paise)` | `32,824 \| 1,167,486,966,531` paise | `0` |
| **`payroll_runs`** | `count(*) \| sum(total_gross_paise) \| sum(total_deductions_paise) \| sum(total_net_paise)` | `801 \| 64,992,277,959 \| 4,697,977,577 \| 60,294,300,382` paise | `0` |
| **`payslips`** | `count(*) \| sum(gross_earnings) \| sum(net_pay)` | `29,913 \| 651,182,779.59 \| 604,203,003.82` INR | `0` |
| **`payment_batches`** | `count(*) \| sum(total_amount_paise)` | `482 \| 40,495,139,590` paise | `0` |
| **`payment_batch_items`** | `count(*) \| sum(amount_paise)` | `19,958 \| 40,495,139,590` paise | `0` |
| **`payroll_payment_transactions`** | `count(*) \| sum(expected_amount_paise) \| sum(paid_amount_paise)` | `27 \| 120,000,000 \| 60,000,000` paise | `0` |
| **`payout_webhook_events`** | `count(*)` | `3` | `0` |
| **`statutory_compliance_configs`** | `count(*)` | `772` | `0` |
| **`statutory_compliance_signoffs`** | `count(*)` | `8` | `0` |
| **`payroll_audit_logs`** | `count(*)` | `35,489` | `0` |

## 3. Restored Database Schema Drift Inspection

Ran [`inspect_schema_drift`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/core/readiness.py#L22-L74) on `payroll_verify_restored_20261207`:
- `revision_match`: `true` (`["20261207100002"]`)
- `missing_tables`: `0`
- `missing_columns`: `0`
- `schema_drift`: `false`

## 4. RPO / RTO Guidelines & Safe Rollback Procedure

- **Measured Logical Backup / Restore Throughput (Synthetic 33.19 MB DB on Local Loopback)**:
  - `pg_dump -Fc`: `~7.19 MiB/s` (`4.40 s`)
  - `pg_restore` (single-threaded with index builds & FK validation): `~1.06 MiB/s` (`29.83 s`)
- **Production Targets**:
  - **RPO**: With WAL continuous archiving / managed point-in-time recovery (PITR) + scheduled automated pre-cutover snapshots, target RPO `<= 5 minutes` (or zero-loss synchronous standby where enabled). Note: local Windows verification proves logical `-Fc` backup/restore mechanics; WAL shipping / PITR replay against cloud/managed storage must be validated in the target Linux production environment.
  - **RTO**: Pre-cutover restore validation for small-to-medium datasets completes in minutes (`~30s` at `~30k` employees logical size); for multi-GB production databases, combine base snapshots + parallel `-j` restore jobs + PITR recovery target `<= 30 minutes`.
- **Safe Cutover & Financial Safety Rules**:
  1. Never run `alembic upgrade` before taking a fresh `pg_dump -Fc` snapshot and verifying `alembic heads` is single-head.
  2. Never run schema migrations while `payroll_runs.status = 'PROCESSING'` or active `payment_batches.status = 'PROCESSING'` jobs are uncommitted.
  3. Drain Celery `payroll` queues cleanly before downtime/cutover (`stop_grace_period: 60s` configured in [`docker-compose.payroll.yml`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/deploy/docker-compose.payroll.yml#L107)).
  4. Never force-downgrade `20261207100002` after external CA signoff records (`statutory_compliance_signoffs`) or webhook idempotency records (`payout_webhook_events`) exist in production; restore the pre-migration snapshot instead so immutable audit logs and bank reconciliation proofs are preserved.
