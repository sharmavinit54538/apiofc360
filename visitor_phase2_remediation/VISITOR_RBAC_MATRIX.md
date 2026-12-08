# Visitor RBAC matrix

| Actor | Read/create/update/cancel | Check-in/out |
|---|---|---|
| Tenant owner, HR admin | Tenant-wide | Tenant-wide |
| Employee, manager | Own hosted visits | Denied unless explicit action permission |
| Reception/security | Explicit `visitors:<action>` claim | Explicit `visitors:<action>` claim |
| Platform super admin | Denied | Denied |
| Unknown role | Denied | Denied |

Location scope and database permission resolution remain open.

## Phase 2 closeout update — 2026-12-08

Current visitor source checks database tenant membership and assigned permissions, uses organization timezone for date filters, and exposes core database-backed statistics. Eight focused unit tests passed. A disposable native PostgreSQL 18 cluster was verified at 127.0.0.1:55443 with a non-superuser runner. Empty-database migration failed at the pre-existing `20261205140000` safety guard because 12 tables were missing. No visitor migration or PostgreSQL integration test passed. Approval, branch scope, passes, notifications, audit, retention, exports, full metrics and benchmarks remain open. Production decision remains **NO-GO**.
