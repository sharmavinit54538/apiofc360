# Exit Management API Mapping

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
