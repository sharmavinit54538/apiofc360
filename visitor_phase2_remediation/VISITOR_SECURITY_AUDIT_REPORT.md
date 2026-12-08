# Visitor security audit report

The original API accepted any authenticated tenant user for visitor PII and workflow mutations. The patch denies platform admins, scopes employees to their hosted visits, restricts actions, disables new identity document collection and locks state transitions. Existing identity data remains plaintext and visible to authorized readers. No two-tenant, location or penetration test has run. See the register for V19–V26 and V31–V32.

## Phase 2 closeout update — 2026-12-08

Current visitor source checks database tenant membership and assigned permissions, uses organization timezone for date filters, and exposes core database-backed statistics. Eight focused unit tests passed. A disposable native PostgreSQL 18 cluster was verified at 127.0.0.1:55443 with a non-superuser runner. Empty-database migration failed at the pre-existing `20261205140000` safety guard because 12 tables were missing. No visitor migration or PostgreSQL integration test passed. Approval, branch scope, passes, notifications, audit, retention, exports, full metrics and benchmarks remain open. Production decision remains **NO-GO**.
