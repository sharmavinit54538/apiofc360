# OFC360 Payroll — Linux Migration Results

- **Git Branch / Commit:** `dev` / `ff8a1556cf59c68bebddc1ac6866b1b7aa58ba2d`
- **PostgreSQL:** `18.7` (`127.0.0.1:55432`, disposable DB `payroll_verify_f0d28ca51a70`)
- **Alembic:** `1.20.1`

## Executed Commands & Results
1. `python scripts/check_migrations.py`
   - Result: **PASSED** — Single head `'20261207100002'` verified across **84 revisions** with complete parent chain.
2. `alembic upgrade head` (on empty disposable DB `payroll_verify_f0d28ca51a70`)
   - Result: **PASSED** — Cleanly upgraded from base `0001` through all 84 revisions to `20261207100002 (head)`.
3. `alembic upgrade head` -> `alembic downgrade 20261206130000` -> `alembic upgrade head` (on disposable DB `payroll_verify_roundtrip`)
   - Result: **PASSED** (`ROUNDTRIP_OK`), then dropped `payroll_verify_roundtrip`.
4. `python -m pytest tests/test_alembic_single_head.py tests/test_schema_repair_migration.py -v`
   - `tests/test_alembic_single_head.py`: **4 passed**
   - `tests/test_schema_repair_migration.py`: **2 passed**
5. Windows-only harness note:
   - `tests/test_attendance_postgres_concurrency_and_migrations.py` errored at fixture setup (`tests/attendance_pg_harness.py:33`: `RuntimeError: PostgreSQL 18 binaries not found at C:\Program Files\PostgreSQL\18\bin`) because `attendance_pg_harness.py` hardcodes Windows paths.

