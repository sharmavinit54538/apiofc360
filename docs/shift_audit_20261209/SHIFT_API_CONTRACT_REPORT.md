# Shift API contract review

Inspected routes in `app/attendance/routers/shifts.py` and `app/attendance/routers/me.py`. The changed endpoints preserve existing paths and response shapes:

| Method/path | Request | Response | Authentication/authorization | Change |
|---|---|---|---|---|
| `GET /shifts/{shift_id}/employees` | page, limit | items, total, page, limit | `require_shift_read`; manager hierarchy scope | Total/page now scoped correctly |
| `POST /shifts/{shift_id}/reassign` | target shift, effective date, deactivate flag | counts and effective date | `require_shift_manage` | Adds draft roster count; may return 409 for future deactivation or protected roster |
| `POST /shifts/{shift_id}/assign` | employee IDs, effective interval | assigned count, skipped | `require_shift_manage`; manager team scope | No route change |
| Shift change request creation/approval | Existing schemas | Existing response | Own employee / authorized reviewer route guards | Overlap and protected target roster now return 409 |

Frontend integration: handle 409 conflict messages for overlapping requests and protected rosters. The reassignment response adds `draft_roster_entries`. A complete endpoint/OpenAPI inventory and contract test are still pending.
