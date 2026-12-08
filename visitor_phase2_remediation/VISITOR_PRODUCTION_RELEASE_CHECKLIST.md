# Visitor production release checklist

- [ ] Complete V01–V30 applicable capabilities and high/critical fixes.
- [ ] Resolve permissions from the deployed tenant RBAC policy and test all roles.
- [ ] Run migrations on disposable PostgreSQL and rehearse rollback.
- [ ] Pass two-tenant, concurrency, lifecycle, privacy and API contract tests.
- [ ] Measure all four benchmark sizes and inspect query plans.
- [ ] Review retention, existing identity data, notification and location policies.
- [ ] Obtain deployment approval. No deployment was performed.

## Phase 2 closeout update — 2026-12-08

Current visitor source checks database tenant membership and assigned permissions, uses organization timezone for date filters, and exposes core database-backed statistics. Eight focused unit tests passed. A disposable native PostgreSQL 18 cluster was verified at 127.0.0.1:55443 with a non-superuser runner. Empty-database migration failed at the pre-existing `20261205140000` safety guard because 12 tables were missing. No visitor migration or PostgreSQL integration test passed. Approval, branch scope, passes, notifications, audit, retention, exports, full metrics and benchmarks remain open. Production decision remains **NO-GO**.
