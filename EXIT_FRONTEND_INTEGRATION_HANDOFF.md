# OFC360 Exit Management Frontend Integration Handoff

## New Endpoint: Notice Period Adjustment (E18)
- **Method & Path**: `PATCH /exits/{id}/notice-period`
- **Auth**: Bearer JWT, role `hr_admin` (Super Admin rejected with 403)
- **Request Body (`NoticePeriodAdjustmentRequest`)**:
  - `adjustment_type`: `"EXTENSION" | "EARLY_RELEASE" | "WAIVER" | "BUYOUT"`
  - `revised_last_working_date`: `YYYY-MM-DD | null`
  - `notice_days_served`: `int (0..365) | null`
  - `reason`: `string (5..500 chars)`
  - `buyout_approved`: `bool` (default `false`)
  - `waiver_approved`: `bool` (default `false`)
- **Response**: `APIResponse[ExitResponse]` (200 OK)
- **Error Codes**: `400` (invalid date), `403` (unauthorized/self-approval), `404` (not found), `409` (terminal exit status)
