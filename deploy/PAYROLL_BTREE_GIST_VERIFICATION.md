# OFC360 Payroll — PostgreSQL `btree_gist` & Leave Occupancy Verification

- **PostgreSQL:** `18.7`
- **Extension Verified:** `btree_gist` version `1.8` (`SELECT extname, extversion FROM pg_extension`)
- **Exclusion Constraint Verified:**
  - `ex_leave_requests_active_occupancy` (`contype = 'x'`):
    `EXCLUDE USING gist (employee_id WITH =, ofc_leave_occupancy(start_date, end_date, (duration_type)::text) WITH &&) WHERE (((status)::text = ANY ((ARRAY['PENDING'::character varying, 'APPROVED'::character varying])::text[])))`
- **Idempotency Constraint Verified:**
  - `uq_leave_requests_employee_idempotency`: `UNIQUE (employee_id, idempotency_key)`

## Test Results
1. `pytest tests/test_leave_occupancy_l02.py tests/test_legacy_leave_writers_postgres.py tests/test_leave_reconciliation_postgres.py -v`
   - `test_leave_occupancy_l02.py`: **6 passed**
   - `test_legacy_leave_writers_postgres.py`: **6 passed**
   - `test_leave_reconciliation_postgres.py`: **1 passed**
2. Live PostgreSQL 18.7 Concurrent Full-Day & Half-Day Overlap Verification:
   - Full-day (`FULL_DAY`) vs concurrent `FULL_DAY` / `HALF_DAY`: **REJECTED** with SQLSTATE `23P01` (`ExclusionViolation`).
   - Split half-days (`FIRST_HALF` + `SECOND_HALF` on same day): **ALLOWED**; concurrent duplicate `SECOND_HALF`: **REJECTED** (`23P01`).
   - Concurrent `FULL_DAY` race on same date: **1 INSERTED, 1 REJECTED (`23P01`)**.
   - `REJECTED` leave followed by `PENDING` leave on same date: **BOTH INSERTED** (partial index `WHERE status IN ('PENDING', 'APPROVED')` works as designed).

