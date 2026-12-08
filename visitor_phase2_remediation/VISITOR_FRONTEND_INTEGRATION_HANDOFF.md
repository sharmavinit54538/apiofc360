# Visitor frontend integration handoff

Canonical seven route shapes and legacy response models are retained. `DELETE /{visitor_id}` now cancels a scheduled visit and retains its row; other states return 409. Contact must be a bounded phone-like string. `scheduled_at` must carry an offset. Identity document fields are rejected on create/update. Employee reads are limited to own hosted visits. Approval, categories, pass, dashboard and export endpoints are unavailable.

## Phase 2 closeout update — 2026-12-08

Current visitor source checks database tenant membership and assigned permissions, uses organization timezone for date filters, and exposes core database-backed statistics. Eight focused unit tests passed. A disposable native PostgreSQL 18 cluster was verified at 127.0.0.1:55443 with a non-superuser runner. Empty-database migration failed at the pre-existing `20261205140000` safety guard because 12 tables were missing. No visitor migration or PostgreSQL integration test passed. Approval, branch scope, passes, notifications, audit, retention, exports, full metrics and benchmarks remain open. Production decision remains **NO-GO**.
