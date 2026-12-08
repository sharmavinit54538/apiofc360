# Visitor API mapping

All paths below are under the canonical `/visitors` router included by `app/api/v1/router.py`; deployment prefixes depend on app configuration. Bearer JWT and company claim required.

| Method | Route suffix | Action | Request | Response |
|---|---|---|---|---|
| GET | `/` | `read` | none | `VisitorPage` |
| POST | `/` | `create` | VisitorCreate | `VisitorResponse` |
| GET | `/{visitor_id}` | `read` | none | `VisitorResponse` |
| PATCH | `/{visitor_id}` | `update` | VisitorUpdate | `VisitorResponse` |
| DELETE | `/{visitor_id}` | `cancel` | none | `204 empty` |
| POST | `/{visitor_id}/check-in` | `check_in` | none | `VisitorCheckInResponse` |
| POST | `/{visitor_id}/check-out` | `check_out` | none | `VisitorResponse` |

Success: 200 except create 201 and cancel 204. Errors include 401 unauthenticated, 403 forbidden, 404 cross-tenant or missing visitor, 409 invalid transition, 422 invalid request. List has page/limit/status/host/date/search filters. Automated API response tests and OpenAPI snapshot remain open.

Phase 2 route: `GET /visitors/statistics`, bearer authentication, `visitors.read` or own-host scope, tenant predicate, no request body, `APIResponse[VisitorStatistics]`, 200/401/403/422 responses. Eight routes now import. Remaining metrics and API contract tests are open.

## Phase 2 closeout update — 2026-12-08

Current visitor source checks database tenant membership and assigned permissions, uses organization timezone for date filters, and exposes core database-backed statistics. Eight focused unit tests passed. A disposable native PostgreSQL 18 cluster was verified at 127.0.0.1:55443 with a non-superuser runner. Empty-database migration failed at the pre-existing `20261205140000` safety guard because 12 tables were missing. No visitor migration or PostgreSQL integration test passed. Approval, branch scope, passes, notifications, audit, retention, exports, full metrics and benchmarks remain open. Production decision remains **NO-GO**.
