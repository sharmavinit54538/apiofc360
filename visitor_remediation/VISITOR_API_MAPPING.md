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
