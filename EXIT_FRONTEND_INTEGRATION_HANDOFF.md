# Exit Management Frontend Integration Handoff

Backend canonical API root: `/api/v1/exits` (`app/api/exits.py`). Use bearer auth; tenant identity must come from the verified session claims, never a client-supplied company ID. This handoff describes backend behavior only; frontend source is absent from this checkout.

## Routes

| Action | Method and route | Input/output |
|---|---|---|
| Resign / own case / withdraw | `POST /resign`; `GET /my-request`; `DELETE /my-request` | Resignation schema; own Exit response. |
| HR initiate / list / stats / detail | `POST /hr-initiate`; `GET /`; `GET /stats`; `GET /{exit_id}` | Tenant HR authorization. |
| Manager and HR decisions | `PATCH /{exit_id}/manager-approve`, `/manager-reject`, `/approve`, `/reject` | Optional remarks query; returns current Exit status. |
| Notice, KT, asset return, clearance, interview | `PATCH /{exit_id}/start-notice-period`, `/knowledge-transfer-complete`, `/asset-return`, `/clearance`; `GET /{exit_id}/assets`; `POST /{exit_id}/exit-interview` | Match Pydantic schemas in `app/schemas/exit.py`; only authorized department fields accepted. |
| FnF | `GET /{exit_id}/fnf-preview`; `PATCH /{exit_id}/fnf` | Server recalculates; ignore client-supplied monetary totals. `FnfResponse.payroll_settlement_id` identifies the authoritative Payroll V2 record. |
| Payment reconciliation | `POST /{exit_id}/fnf/confirm-payment` | `payment_reference` (4–100 chars), `bank_utr` (required, 4–100 chars), exact approved `payment_amount`, non-future `payment_date`, optional remarks. This records reconciliation; it does not trigger a transfer. |
| Documents and completion | `GET /{exit_id}/documents`; `POST /{exit_id}/generate-documents`; `PATCH /{exit_id}/complete` | Authorized document actions. Completion deactivates at effective date and revokes sessions independently of unrelated optional workflow work. |

Payroll V2 routes are `/api/v2/payroll/full-and-final` and `/{settlement_id}/{calculate|submit-for-review|approve|finalize|initiate-payment|confirm-payment|reject|settle}`. Use the Payroll V2 settlement ID from the exit FnF response for settlement actions. Do not use Exit ID as settlement ID unless the response explicitly shows equality.

## Workflow states and client behavior

Backend states include `DRAFT`, `SUBMITTED`, `PENDING_MANAGER_APPROVAL`, `MANAGER_APPROVED`, `PENDING_HR_APPROVAL`, `HR_APPROVED`, `NOTICE_PERIOD`, `KNOWLEDGE_TRANSFER_PENDING`, `ASSET_RETURN_PENDING`, `NO_DUES_PENDING`, `EXIT_INTERVIEW_PENDING`, `FNF_PENDING`, `FNF_FINALIZED`, `SETTLED`, `COMPLETED`, rejection states, and `CANCELLED`. Server response is authoritative; do not advance status optimistically. Refresh the exit case after each mutation. Completion at its effective date is allowed independently of optional KT/asset/clearance/payment delays.

After mutation invalidate/refetch: exit list and dashboard for the tenant, case detail, own request, assets, clearance, documents, FnF preview, and FnF projection. On `401` refresh/re-authenticate; on `403` show permission denial; on `404` show unavailable case; on `409` refresh state and present reconciliation/state conflict; on `422` show field validation; on `400` show business validation. Use the standard envelope `{success,message,data,errors}` and support FastAPI validation error variants. Never label manual reconciliation as a completed bank transfer.

## Permissions

- Employee: own resignation and own case resources.
- Manager: own case plus direct reports; manager decision and assigned KT/clearance tasks.
- HR Admin: HR initiation, tenant listing, HR decisions, notice, HR clearance, interview, document generation, effective-date completion.
- IT Admin: authorized asset return and IT/security clearance tasks only.
- Finance/Payroll: FnF/payment actions only with matching Payroll V2 permission grants. Reconciliation requires explicit permission.
- Super Admin: no tenant operational Exit or Payroll access.

Frontend button gating is convenience only; backend authorization remains mandatory. Cache invalidation is essential after deactivation; clear any active-user, session, or employee-context cache on the completion response. Preserve history in client views where authorized.

## Integration tasks

Align Exit API clients, query/mutation hooks, TS types, route guards, settlement views, document download links, and cache keys in the frontend repository. Validate transitions, authorization, amounts, payment references/UTRs, retries, and effective-date deactivation in browser E2E tests. Backend checks currently recorded in [EXIT_MANAGEMENT_TEST_RESULTS.md](EXIT_MANAGEMENT_TEST_RESULTS.md); overall release is blocked until frontend and document suite verification are complete.
