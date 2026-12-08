# Visitor database migration report

No migration was added or run. The existing `7489259cd72d` revision creates the visitor table with primary and foreign keys plus three indexes. It lacks status and timestamp check constraints, compound tenant/host relationships and idempotency storage. Disposable PostgreSQL and Alembic execution are required before release. Do not run the existing downgrade against production: it drops the table.

Native PostgreSQL 18 disposable identity: database `visitor_verify_empty`, 127.0.0.1:55443, non-superuser. Empty migration command: `python scripts/visitor_disposable_pg.py run --database visitor_verify_empty -- C:\Python314\python.exe -m alembic upgrade head`. Exit 1 at `20261205140000_repair_missing_registered_tables.py`: 12 missing tables, guard refused broad repair. No visitor migration added or executed. `pg_ctl` start failed with restricted-token error 87; direct `postgres.exe` started the isolated cluster.

## Phase 2 closeout update — 2026-12-08

Current visitor source checks database tenant membership and assigned permissions, uses organization timezone for date filters, and exposes core database-backed statistics. Eight focused unit tests passed. A disposable native PostgreSQL 18 cluster was verified at 127.0.0.1:55443 with a non-superuser runner. Empty-database migration failed at the pre-existing `20261205140000` safety guard because 12 tables were missing. No visitor migration or PostgreSQL integration test passed. Approval, branch scope, passes, notifications, audit, retention, exports, full metrics and benchmarks remain open. Production decision remains **NO-GO**.
