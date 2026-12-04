# Exit Management Frontend Integration Handoff

This handoff reflects the routes and Pydantic schemas in the current backend checkout. Canonical root: /api/v1. The exits router is mounted at /exits, so use /api/v1/exits/{...}. A second compatibility mount exists at /api/v1/offboarding/exits/{...}; prefer the canonical exits paths. Authenticated requests use the existing bearer token/session mechanism. Tenant ID must come from verified claims, never from request payloads.

## Response envelopes

Successful Exit API responses use { success: true, message, data, errors: null }. List data is { items, total, page, limit, pages }. Errors use a non-2xx HTTP status and { success: false, message, data: null, errors: [{ field, message }], request_id? }. Expect 401 for missing/invalid auth; 403 for role/permission denial; 404 for missing or cross-tenant objects; 409 for invalid workflow state, duplicate payment, or completion before the effective date; 422 for request/schema validation; 400 for business validation; 500 for database failures. Handle both FastAPI validation details and the application error envelope.

## Routes and request contracts

| Workflow | Method and canonical route | Request | Response data |
|---|---|---|---|
| Submit own resignation | POST /api/v1/exits/resign | ResignationRequest: last_working_date, reason (one of Better Opportunity, Higher Studies, Relocation, Personal Reasons, Health Issues, Retirement, Contract End, Career Change, Other), personal_email, personal_phone (10–20 chars), optional comments, optional notice_period_days_required, notice_waived, notice_buyout. Do not send employee_id; identity is derived from auth. Exit type is fixed to resignation. | ExitResponse |
| Initiate HR exit | POST /api/v1/exits/hr-initiate | ExitInitiationRequest: employee_id UUID, last_working_date, exit_type, reason, optional comments, personal_email, personal_phone, notice_period_days_required, notice_waived, notice_buyout, effective_date. Types: resignation, termination, retirement, contract_end, layoff, mutual_separation, probation_failure, medical_separation, death. Retirement/contract_end require effective_date. | ExitResponse |
| Read own request | GET /api/v1/exits/my-request | No body | ExitResponse |
| Withdraw own request | DELETE /api/v1/exits/my-request | No body | null data |
| List cases | GET /api/v1/exits?status={status}&search={text}&page={n}&limit={n} | Query only. page defaults 1, limit defaults 20 and max 100. | ExitListResponse |
| Dashboard | GET /api/v1/exits/stats | No body | ExitDashboardStats |
| Read case | GET /api/v1/exits/{id} | UUID path | ExitResponse |
| HR approve/reject | PATCH /api/v1/exits/{id}/approve or /reject?remarks={text} | No JSON body; remarks is an optional query parameter. | ExitResponse |
| Manager approve/reject | PATCH /api/v1/exits/{id}/manager-approve or /manager-reject?remarks={text} | No JSON body; remarks is an optional query parameter. | ExitResponse |
| Start notice | PATCH /api/v1/exits/{id}/start-notice-period | No body | ExitResponse |
| Read asset checklist | GET /api/v1/exits/{id}/assets | No body | Array of AssetReturnResponse |
| Record asset return | PATCH /api/v1/exits/{id}/asset-return | AssetReturnCreate: asset_name, return_status (PENDING or RETURNED), optional return_date, hr_remarks. | AssetReturnResponse |
| Update departmental clearance | PATCH /api/v1/exits/{id}/clearance | ClearanceUpdate: any subset of it_clearance, hr_clearance, finance_clearance, admin_clearance, manager_clearance, security_clearance as booleans. Send only fields the actor's department is authorized to update. | ClearanceResponse |
| Record knowledge transfer | PATCH /api/v1/exits/{id}/knowledge-transfer-complete | KTCreate: projects_handed_over (required), optional documentation_url, replacement_assigned_id, manager_remarks, is_completed, completion_date. | KTResponse |
| Submit exit interview | POST /api/v1/exits/{id}/exit-interview | ExitInterviewCreate: interview_date, interviewer_name, reason_for_leaving, optional feedback/suggestions, would_rejoin, rating 1–10. | ExitInterviewResponse |
| Preview FnF | GET /api/v1/exits/{id}/fnf-preview | No body | FnfPreviewResponse (fields below) |
| Recalculate legacy FnF | PATCH /api/v1/exits/{id}/fnf | FnfCreate has optional/default-zero Decimal fields; backend ignores client-provided amounts and recalculates from payroll preview. Send an empty object to request a fresh server calculation. | FnfResponse |
| Reconcile legacy FnF payment | POST /api/v1/exits/{id}/fnf/confirm-payment | payment_reference (4–100 chars), payment_amount (Decimal INR), payment_date (ISO date), bank_utr (required, 4–100 chars), optional remarks. This records authorized manual reconciliation; it does not initiate a bank transfer. | FnfResponse |
| Read documents | GET /api/v1/exits/{id}/documents | No body | Array of ExitDocumentResponse |
| Generate documents | POST /api/v1/exits/{id}/generate-documents | No body | Array of ExitDocumentResponse |
| Complete exit | PATCH /api/v1/exits/{id}/complete | No body. Server enforces effective date, KT, assets, clearance, paid FnF, and valid final transition. | ExitResponse |

The separate payroll Full & Final workflow is mounted under /api/v2/payroll. It exposes GET/POST /api/v2/payroll/full-and-final, then POST /{fnfId}/calculate, /submit-for-review, /approve, /finalize, /initiate-payment, /confirm-payment, /reject, and /settle. Use the matching request schemas from the payroll v2 API. Those endpoints have separate settlement IDs and permission checks; do not assume the exit case UUID is a payroll FnF UUID. Coordinate the relationship between the legacy exit FnF row and payroll v2 settlement before wiring one UI action to both APIs.

## Response data shapes

ExitResponse: id, employee_id, last_working_date, reason, comments, personal_email, personal_phone, status, manager_remarks, hr_remarks, created_at, updated_at, exit_type, effective_date, initiated_by, initiated_by_role.

ExitListResponse: items containing id, employee_id, employee_name, employee_code, department, status, last_working_date, reason, created_at; plus total, page, limit, pages.

ExitDashboardStats: pending_resignations, pending_manager_approval, pending_hr_approval, employees_in_notice_period, pending_knowledge_transfer, pending_asset_return, pending_no_dues, pending_exit_interviews, pending_final_settlement, completed_exits.

FnfPreviewResponse: exit_id, employee_id, employee_name, joining_date, last_working_date, tenure_years, basic_monthly, da_monthly, gross_monthly, last_salary, base_pending_salary, arrears, pending_salary, leave_encashment, unused_leave_days, leave_breakup, gratuity, gratuity_ceiling, bonus, incentives, recoveries, notice_recovery, required_notice_days, actual_notice_days, notice_shortfall_days, notice_payout, notice_waived, notice_buyout, asset_recovery, loan_recovery, other_deductions, total_earnings, total_deductions, net_payable_amount, payment_status. Amounts are in INR; treat preview as server-authoritative, display with organization currency settings.

FnfResponse includes settlement id/exit_id, itemized amounts, net_payable_amount, payment_status, payment_date, settlement status, breakup, statement path/hash, settled_at, and generated letters metadata. AssetReturnResponse includes id, exit_id, asset_name, return_status, return_date, hr_remarks. ClearanceResponse includes id, exit_id, six department booleans, overall_status. KTResponse includes the handover fields and completion flag/date. ExitDocumentResponse includes id, exit_id, document_type, file_path, generated_at; use authorized backend download routes rather than exposing storage paths directly.

## Roles and permissions

- Employee: own resignation submit/read/withdraw, own case/assets/documents only.
- Manager: direct-report case visibility, manager approval/rejection, KT, and manager clearance. The API checks the direct reporting relationship.
- HR Admin: HR-initiated exits, case list/stats, HR decisions, notice period, HR clearance, interview, document generation, and complete exit.
- IT Admin: tenant-admin asset-return operation and IT/security clearance only. HR-only list/termination/interview/document/completion routes reject IT Admin.
- Finance Admin: FnF/payment operations only when the payroll permission helper grants the operation. Relevant permission names include payroll.read, payroll.fnf.manage, payroll.fnf.approve, payroll.payment.reconcile, payroll.payment.initiate, payroll.approve, and payroll.finalize. The legacy payment route requires payroll.payment.reconcile or payroll.fnf.approve.
- Payroll Admin: FnF manage/read according to payroll permission configuration; verify whether it has approval/reconciliation grants before showing those actions.
- Organization Owner: tenant-scoped permissions according to payroll/HR route dependencies.
- Super Admin: denied tenant exit operations.

Clearance writes are department-specific: IT/security → IT Admin; HR → HR Admin; Finance → Finance Admin/Payroll Admin; manager → assigned direct manager; administration → Organization Owner/HR Admin. A manager clearance request is additionally ownership-checked. Frontend button hiding is not authorization; show actionable 403 messages if a permission changes.

## State transitions

The canonical statuses are DRAFT, SUBMITTED, PENDING_MANAGER_APPROVAL, MANAGER_APPROVED, MANAGER_REJECTED, PENDING_HR_APPROVAL, HR_APPROVED, HR_REJECTED, NOTICE_PERIOD, KNOWLEDGE_TRANSFER_PENDING, ASSET_RETURN_PENDING, NO_DUES_PENDING, EXIT_INTERVIEW_PENDING, FNF_PENDING, FNF_FINALIZED, SETTLED, COMPLETED, CANCELLED. Rejected cases can be resubmitted as SUBMITTED. The current manager approval action advances from PENDING_MANAGER_APPROVAL to PENDING_HR_APPROVAL (record this as one API transition); HR approval advances to HR_APPROVED; HR rejection advances to HR_REJECTED. Notice begins only after HR approval. Completion is permitted only from SETTLED and the endpoint is idempotent once COMPLETED.

The state machine also defines post-notice stages, but several workflow mutations do not yet consistently advance the case status through every stage. Treat the API's returned status as authoritative and do not synthesize later statuses in the client. Backend workflow status advancement and the legacy/v2 FnF relationship remain release risks; see the fix report.

## Cache invalidation and UI behavior

After any successful mutation, invalidate/refetch: [exits, companyId, current filters/page], [exit, id], [exit, id, assets], [exit, id, clearance], [exit, id, documents], [exit, id, fnf-preview], [exit, id, fnf], [exit, my-request], and [exit, dashboard, companyId]. Reconcile pagination totals and dashboard counts from server results. Do not optimistically advance the workflow or payment state; refetch the canonical case after success. On errors, keep server state, surface message/errors, and allow retry only for safe idempotent reads/recalculations. Never display “paid out” for manual reconciliation; show “payment reconciled” and the saved reference/UTR only to authorized users.

## Frontend files to align

Review/update exitsApi.ts, offboardingApi.ts, useExitData.ts, useSettlementActions.ts, useResignationActions.ts, useClearanceActions.ts, createExitCase.ts, EmployeeExitPage.tsx, exit-related route guards, query/mutation hooks, TypeScript schemas/interfaces, documentTemplates.ts, and exit/clearance/settlement components. The current checkout did not contain these frontend files, so this is an integration handoff rather than a claim that frontend work is complete.

## Known API contract caveats

- The list/statistics/termination/HR decision routes are HR Admin only; prior shared tenant-admin access to IT Admin has been narrowed.
- FnF preview/update/payment use payroll permission checks and tenant-scoped IDs.
- The legacy payment request schema now requires bank_utr and enforces reference/UTR minimum lengths. Payment date must not be in the future, amount must equal the approved settlement, and duplicate identifiers are rejected.
- Asset return schema currently only supports PENDING/RETURNED; damaged/missing return statuses are not available through this endpoint.
- The current integration test database is missing compensations.effective_to required by the ORM; apply the correct non-production migration state before running real payroll integration tests. Do not use production data for validation.
