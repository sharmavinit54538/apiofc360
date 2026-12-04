# Exit Management API Mapping

## Revalidation update — 2026-12-04

Focused backend regression status: **46/46 exit-management tests pass**. Contract updates to reflect in clients: list and statistics are tenant-scoped HR Admin operations; FnF payment reconciliation requires a 4–100 character payment reference and bank UTR, rejects future payment dates and duplicate identifiers, validates the reconciled amount against the settlement, and records reconciliation rather than initiating a transfer. Completion is idempotent for completed cases and rejects attempts before the effective/last-working date. The full route/request/response handoff is in `EXIT_FRONTEND_INTEGRATION_HANDOFF.md`.

Integration caveat: payroll/FnF DB-backed validation is blocked by missing `compensations.effective_to` in the shared test DB; test DB inspection reported two Alembic heads and no migration was applied. The latest related integration batch had 8 failures, 5 passes, 8 skips, and 15 setup errors. Do not mark the integration mapping production-verified. Legacy exit FnF and `/api/v2/payroll/full-and-final` settlements retain separate IDs pending an explicit mapping decision.

Router: app/api/exits.py, prefix /exits. Confirm application router registration for the deployed /api/v1 prefix.

| Operation | Method and route | Backend status |
|---|---|---|
| Employee resignation | POST /exits/resign | Exists; authenticated user identity. |
| HR initiated exit | POST /exits/hr-initiate | Exists; tenant admin and HR service checks. |
| Own request | GET /exits/my-request | Exists; user scoped. |
| Withdraw own request | DELETE /exits/my-request | Exists; service cancellation policy. |
| Exit list/dashboard | GET /exits, GET /exits/stats | Exists; tenant admin routes. |
| Exit details | GET /exits/{id} | Exists; object tenant/ownership checks. |
| Manager approval/rejection | PATCH /exits/{id}/manager-approve, PATCH /exits/{id}/manager-reject | Exists; direct-report checks. |
| HR approval/rejection | PATCH /exits/{id}/approve, PATCH /exits/{id}/reject | Exists. |
| Notice period | PATCH /exits/{id}/start-notice-period | Exists. |
| Knowledge transfer | PATCH /exits/{id}/knowledge-transfer-complete | Exists. |
| Assets | GET /exits/{id}/assets, PATCH /exits/{id}/asset-return | Exists. |
| Department clearance | GET/PATCH /exits/{id}/clearance | Exists. |
| Exit interview | POST /exits/{id}/exit-interview | Exists. |
| FnF preview/update | GET /exits/{id}/fnf-preview, PATCH /exits/{id}/fnf | Exists; update now recalculates from backend preview. |
| Manual payment reconciliation | POST /exits/{id}/fnf/confirm-payment | Exists; requires reconciliation permission, exact amount, reference, and UTR. Not payment initiation. |
| Document generation | POST /exits/{id}/generate-documents | Exists. |
| Complete exit | PATCH /exits/{id}/complete | Exists; server workflow checks. |

All candidate workflow endpoint families listed in the request are present; no API was added. Frontend payload/type compatibility and cache behavior cannot be verified because frontend files are absent in this checkout.
