# Exit Management API Mapping

Canonical router prefix is `/api/v1/exits` (`app/api/exits.py`); a compatibility offboarding mount may also exist. Authentication and tenant scope come from verified claims.

| Operation | Route | Contract notes |
|---|---|---|
| Submit/inspect/withdraw own resignation | `POST /resign`, `GET /my-request`, `DELETE /my-request` | Own employee identity is resolved from the authenticated user. |
| HR initiate/list/stats/detail | `POST /hr-initiate`, `GET /`, `GET /stats`, `GET /{exit_id}` | HR-authorized, tenant scoped. |
| Manager decisions | `PATCH /{exit_id}/manager-approve`, `PATCH /{exit_id}/manager-reject` | Direct-report validation. |
| HR decisions and notice | `PATCH /{exit_id}/approve`, `/reject`, `/start-notice-period` | HR authorization; transition audited. |
| KT, asset, clearance, interview | `PATCH /{exit_id}/knowledge-transfer-complete`, `/asset-return`, `/clearance`; `GET /{exit_id}/assets`; `POST /{exit_id}/exit-interview` | Department and relationship checks apply. These actions persist applicable state changes. |
| FnF preview and projection | `GET /{exit_id}/fnf-preview`, `PATCH /{exit_id}/fnf` | Amounts are recalculated by Payroll V2; legacy FnF is a linked display projection. |
| Manual payment reconciliation | `POST /{exit_id}/fnf/confirm-payment` | Requires reference and UTR, exact approved amount, non-future date, and authorized payroll permission. Reconciliation only; does not initiate a bank transfer. |
| Documents and completion | `GET /{exit_id}/documents`, `POST /{exit_id}/generate-documents`, `PATCH /{exit_id}/complete` | Completion revokes access at effective date independently of unrelated optional workflow tasks. |

Payroll V2 settlement endpoints are under `/api/v2/payroll/full-and-final`. The exit projection exposes `payroll_settlement_id` in `FnfResponse`. Use V2 settlement APIs for calculate/review/approve/finalize/payment reconciliation/settle; do not create a separate payment action against the legacy row.

Common errors: 401 invalid or missing authentication; 403 role/permission denial; 404 missing or cross-tenant object; 409 invalid stage, duplicate or conflicting historical settlement; 422 malformed request; 400 business validation. Application error envelope is `{success:false,message,data:null,errors:[...]}`. Client should re-fetch case, FnF, assets, clearance, documents, personal request and dashboard queries after successful mutations; never optimistically mark a payment as paid before the server confirms reconciliation.

Implementation references: `app/api/exits.py`, `app/schemas/exit.py`, `app/services/exit_service.py`, `app/services/payroll/full_and_final_service.py`. Backend verification is summarized in [EXIT_MANAGEMENT_TEST_RESULTS.md](EXIT_MANAGEMENT_TEST_RESULTS.md). Frontend integration remains unverified because frontend source is absent from this checkout.
