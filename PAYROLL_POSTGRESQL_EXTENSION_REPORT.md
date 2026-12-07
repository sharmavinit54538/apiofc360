# OFC360 PostgreSQL Extension (`btree_gist`) & Leave Occupancy Report (Task 05)

- **Target Migration**: [`alembic/versions/20261207100000_leave_occupancy_exclusion.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/alembic/versions/20261207100000_leave_occupancy_exclusion.py)
- **Local Host Status**: **`BLOCKED`** on native Windows PostgreSQL 18 (Application Control policy blocks `btree_gist.dll`); **Constraint Intentionally Preserved (`NEVER Weakened`)**.

## 1. Purpose of `20261207100000_leave_occupancy_exclusion.py`

1. Ensures PostgreSQL extension `btree_gist` is enabled (`CREATE EXTENSION IF NOT EXISTS btree_gist`).
2. Creates table `leave_day_occupancy` enforcing a database-level GiST exclusion constraint (`uq_leave_occupancy_company_emp_day_half` with `EXCLUDE USING gist (company_id WITH =, employee_id WITH =, occupancy_date WITH =, half_day_slot WITH =)`) so concurrent or overlapping leave requests for the same employee/date/slot fail atomically in PostgreSQL rather than silently double-booking paid/unpaid leave days consumed by payroll.

## 2. Reproducible Windows Host Error Evidence

When executing clean `base -> head` Alembic migration against empty disposable PG 18 DB `payroll_verify_empty_20261207`:
- Revisions `base -> 20261206130000`: **Exited `0`** cleanly.
- Transition `20261206130000 -> 20261207100000`: Failed cleanly and transactionally with:
  ```text
  asyncpg.exceptions.UndefinedFileError: could not load library "C:/Program Files/PostgreSQL/18/lib/btree_gist.dll": An Application Control policy has blocked this file.
  ```
- Verified via Scenario B migration check (`SCENARIO_B_OK`): PostgreSQL transactional DDL rolled back `20261207100000` cleanly without partial DDL corruption or data loss (`alembic_version` remained intact at `20261206130000`).

## 3. Compliance & Architectural Decisions

- **No Security Bypass**: Windows Application Control / Smart App Control policies were NOT modified or bypassed.
- **No Constraint Weakening**: The `btree_gist` exclusion constraint was NOT stripped, weakened, or bypassed using fake Alembic stamping.
- **Linux / Production Container Readiness**: `btree_gist` is included in standard upstream PostgreSQL contrib distributions (e.g. `postgres:18-alpine` configured in [`deploy/docker-compose.payroll.yml`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/deploy/docker-compose.payroll.yml#L8-L30)). Production/staging execution of `alembic upgrade head` MUST run on the target Linux/container PostgreSQL host and confirm `SELECT extname, extversion FROM pg_extension WHERE extname = 'btree_gist';` succeeds before release.
