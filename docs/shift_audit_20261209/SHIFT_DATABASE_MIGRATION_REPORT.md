# Shift database migration report

`20261209100000_shift_pending_overlap_guard.py` adds a PostgreSQL trigger that takes a transaction-scoped advisory lock per tenant/employee and rejects overlapping `PENDING` date ranges. `NULL end_date` is unbounded. The existing same-day unique index remains. The migration counts existing conflicting pairs and raises before adding the guard; it never deletes or rewrites records. Resolve conflicts through the authorized request workflow, then rerun the upgrade. An initial GiST exclusion implementation failed on local PostgreSQL because Windows Application Control blocked `btree_gist.dll`; the revised trigger avoids that extension.

Before upgrading a disposable copy, run `python -m alembic heads` and confirm one head. Apply with `python -m alembic upgrade head` against an explicitly configured disposable `DATABASE_URL`. Do not point this command at production for verification.

Rollback of this migration: `python -m alembic downgrade 20261208110000` only when this shift migration is the current tip; if later migrations exist, downgrade them in dependency order. Rollback removes the overlap guard and reopens the concurrency defect. A production rollback requires a separate release decision.

Fresh migration, upgraded database, schema parity, and real constraint race tests remain unverified.
