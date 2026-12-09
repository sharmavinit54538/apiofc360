# Visitor API Contract Report

## Endpoints
- `GET /api/v1/visitors` — Paginated list, timezone-aware `date_from`/`date_to` (VIS-12 safe `date.max`), excludes `id_proof_*`
- `POST /api/v1/visitors` — Supports `Idempotency-Key` header (VIS-07), strict phone validation (VIS-11), audit logging (VIS-09)
- `GET /api/v1/visitors/statistics` — Tenant-scoped statistics in company timezone
- `GET /api/v1/visitors/{visitor_id}` — Detail view, includes `checked_out_by` (VIS-10), excludes `id_proof_*`
- `PATCH /api/v1/visitors/{visitor_id}` — Rejects explicit `null` on required fields (VIS-01), audit logged (VIS-09)
- `DELETE /api/v1/visitors/{visitor_id}` — Cancels scheduled visitor without deleting history, audit logged (VIS-09)
- `POST /api/v1/visitors/{visitor_id}/check-in` — Atomic `FOR UPDATE` transition, audit logged (VIS-09)
- `POST /api/v1/visitors/{visitor_id}/check-out` — Atomic `FOR UPDATE` transition, returns `checked_out_by` (VIS-10), audit logged (VIS-09)
