# L02 database constraints

Revision `20261207100000` follows `20261206130000`. It adds optional `idempotency_key` and `idempotency_hash` columns, a per-employee unique key, `btree_gist`, an immutable `ofc_leave_occupancy(date,date,text)` function, and partial GiST exclusion constraint `ex_leave_requests_active_occupancy` for `PENDING` and `APPROVED` requests.

The occupancy range uses two integer slots per calendar day. `FIRST_HALF` and legacy `HALF_DAY` use slot one; `SECOND_HALF` uses slot two. A full day uses both. Multi-day `half_day_dates` conservatively occupies the full span because that field has no morning/afternoon side. Employee UUID is globally unique and foreign-keyed to the tenant's employee record; the constraint cannot mix employees or tenants.

The migration checks existing active pairs before adding the constraint and aborts if any overlap. It must run after the read-only reconciliation query has been reviewed. Exclusion constraint creation takes a table lock; schedule migration with an approved maintenance window. `btree_gist` must be allowed for the migration role. Upgrade and downgrade have **not** been executed against an isolated PostgreSQL database.
