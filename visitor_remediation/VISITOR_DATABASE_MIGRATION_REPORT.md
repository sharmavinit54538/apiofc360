# Visitor database migration report

No migration was added or run. The existing `7489259cd72d` revision creates the visitor table with primary and foreign keys plus three indexes. It lacks status and timestamp check constraints, compound tenant/host relationships and idempotency storage. Disposable PostgreSQL and Alembic execution are required before release. Do not run the existing downgrade against production: it drops the table.
