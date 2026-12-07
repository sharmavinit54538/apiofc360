# Transaction Safety, Concurrency, Crash Recovery & Immutability Report

## Status: PASS on Disposable PostgreSQL 18 & SQLite (With Two Pre-Existing Alembic Operational Notes)

Verified in [cycle_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/cycle_service.py), [run_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/run_service.py), [test_immutability_and_fnf_e2e.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_immutability_and_fnf_e2e.py), [test_payroll_postgres_concurrency.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_postgres_concurrency.py), [test_payroll_worker_recovery.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_worker_recovery.py), and [test_financial_registry_postgres.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_financial_registry_postgres.py).

## 1. Concurrency, Row Locking & Reservation Integrity (Tasks 13, 15, 16)

- **PostgreSQL 18 Concurrency (`test_payroll_postgres_concurrency.py`)**: Verified row-level `FOR UPDATE` locking and concurrent execution protection against double calculation, double finalization, and concurrent salary/reservation races.
- **Unique Active Financial Source Reservation (`uq_pfr_active_source`)**: Confirmed `PayrollFinancialReservation` partial/unique constraint blocks concurrent double-reservation (`IntegrityError` / clean service rejection) for both regular runs and FnF settlements (`test_financial_registry_postgres.py`).
- **Crash Recovery (`test_payroll_worker_recovery.py`)**: Verified worker process OS-kill recovery and clean re-drive without duplicating payslips, postings, or financial reservations.

## 2. Atomic Rollback & Historical Run Immutability (Tasks 14 & 19)

- **Mid-Run Commit Failure Rollback (`test_immutability_and_fnf_e2e.py`)**: Simulated a database commit/audit failure mid-run and confirmed full SQLAlchemy transaction rollback (`PayrollRunEmployee` and `Payslip` counts remain `0`, with clean retry possible afterwards).
- **Period Reopen & Attendance Unlock Hardening (`app/services/payroll/cycle_service.py`)**: Extracted `_assert_no_immutable_runs` and blocked both `reopen_cycle` and `unlock_attendance` with `409 Conflict` whenever a cycle/period is closed/locked or contains any run in `APPROVED`, `FINALIZED`, `LOCKED`, `PAYMENT_PENDING`, `PARTIALLY_PAID`, `PAID` or any `PAID` payslip.
- **Rule Seed & Historical Recalculation Protection (`test_immutability_and_fnf_e2e.py`)**: Verified that mutating `StateStatutoryRule` / `FinancialYearTaxRule`, invoking `StatutoryService.seed_state_statutory_rules(...)`, or attempting to replay `PayrollRunService.execute_run_calculation` on a finalized historical run neither alters posted historical payslips nor permits post-finalization recalculation (`409` / preserved historical amounts).

## 3. Alembic Migration Verification & Pre-Existing Blockers Found (Task 26 Note)

- Resolved duplicate Alembic head collision so `.venv-payroll-verify\Scripts\python.exe -m alembic heads` reports a single head: **`20261207100001 (head)`**.
- Fixed nullable parity in [statutory_pf_profiles.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/models/statutory_pf_profiles.py) (`company_id` `nullable=False` matching `20261207100001`).
- Verified `alembic downgrade 20261207100000` and `alembic upgrade head` (`20261207100001`) cleanly on disposable PostgreSQL 18 (`127.0.0.1:55441/payroll_verify_f0d28ca51a70`).
- **Two Pre-Existing Migration Blockers Identified on Empty/Windows Environments**:
  1. `20261205140000_repair_missing_registered_tables.py` aborts with `RuntimeError: Unexpected schema drift: 12 missing tables` during fresh linear upgrade when newer ORM tables exist in `Base.metadata` (including 4 `leave_policy_assignment` tables lacking migrations and 8 tables created in `20261206100000..20261207100001`).
  2. `20261207100000_leave_occupancy_exclusion.py` executes `CREATE EXTENSION IF NOT EXISTS btree_gist`, which fails on this Windows host because Windows Application Control blocks `btree_gist.dll`. Linux PostgreSQL deployment targets must allow/install `btree_gist`, and linear CI migrations should repair/sequence `20261205140000` before `20261206100000+`.

## 4. Post-Edit Regression Evidence

- **PostgreSQL Batch 2** (`10` PG suites on `127.0.0.1:55441`): **`47 passed in 179.82s`**.
- **Unit/SQLite Batch 1** (`17` suites incl. `test_immutability_and_fnf_e2e.py`, `test_payroll_lock_arrears_ot_parallel.py`, `test_schema_repair_migration.py`): **`386 passed in 131.59s`**.
