# OFC360 Payroll Frontend Integration Handoff

## Status: BLOCKED — frontend repository unavailable

No React/TanStack Start/Vite sources were present in this workspace; no frontend files were changed or built. Use the registered backend routes and Pydantic models as contract source. The complete route inventory remains in `PAYROLL_API_MAPPING.md`.

### Permissions and role defaults

The 15 core permissions are `payroll.read`, `payroll.calculate`, `payroll.validate`, `payroll.process`, `payroll.review`, `payroll.approve`, `payroll.finalize`, `payroll.payment.initiate`, `payroll.payment.reconcile`, `payroll.reports`, `payroll.payslip.self`, `payroll.settings.manage`, `payroll.salary.manage`, `payroll.fnf.manage`, and `payroll.fnf.approve`. Use `GET /api/v2/payroll/me/permissions` for the caller’s backend permissions. Defined defaults: Org Owner/Company Admin/Admin/CEO receive all 15; HR Admin/HR Manager/HR/CHRO receive HR operational permissions, reports, payslip, settings, salary and FnF management; Payroll Admin receives payroll operations without approve/finalize/payment reconciliation; Finance Admin/CFO/Executive receive review, approve, finalize, payment initiate/reconcile, reports and FnF approve; COO is read/review/reports/self-payslip; manager/employee/intern and limited executives are self-payslip only; IT Admin receives none. Backend authorization remains authoritative.

### Lifecycle, exceptions, and payment request

Payroll run statuses are persisted as strings and include `DRAFT`, `PROCESSING`, `PROCESSED`, `APPROVED`, `FINALIZED`, `PAID`, `VOID`, `FAILED`, `REJECTED`, and `CANCELLED`; allowed transitions are enforced by backend state machines. Do not infer a transition from UI state.

- `GET /api/v2/payroll/runs/{runId}/exceptions` lists persisted validation exceptions.
- `POST /api/v2/payroll/runs/{runId}/exceptions/{exceptionId}/resolve` body: `{ "action": "RESOLVED" | "ACKNOWLEDGED" | "IGNORED", "resolution_note": "..." }`; note length 3–1000.
- `POST /api/v2/payroll/runs/{runId}/mark-paid` (alias `/pay`) accepts `PayrollRunMarkPaidRequest`: optional `paymentReference` (4–150), `bankUtr` (max 150), `paymentMode` (default `MANUAL_BANK`, max 30), `paymentDate`, nonnegative `amountPaise`, `evidenceNotes` (max 1000), `evidenceUrl` (max 500), and optional `employeePayments` array. Each employee entry requires `employeeId` and `paymentReference` (4–150); optional `amountPaise`, `bankUtr`, `paymentDate`, `evidenceNotes`, and `failureReason`; `paymentMode` defaults to `BANK_TRANSFER`, status defaults to `PAID`.
- **Incompatibility:** An empty mark-paid request cannot provide manual reconciliation evidence and must not be used by the frontend to assert a bank payment. Obtain required payment reference/UTR/evidence and exact paise reconciliation; partial payment behavior is persisted per employee when supported by service validation. Never equate “mark-paid request submitted” with external bank settlement.

### Employee documents and FnF

- Self payslips: `GET /api/v2/payroll/my-payslips` and `GET /api/v2/payroll/my-payslips/{runId}/download`.
- Provision slips: `GET /api/v2/payroll/my-provision-slips` (also `GET /api/v2/payroll/employee/provision-slips`).
- Run payslip breakdown/download: `GET /api/v2/payroll/runs/{runId}/employees/{employeeId}/payslip` and `/download`.
- FnF lifecycle routes are under `/api/v2/payroll/full-and-final/{fnfId}`: calculate, submit-for-review, approve, finalize, initiate-payment, confirm-payment and reject. Confirm payment requires payment reference and bank UTR in its request schema.
- Authorized reports: `GET /api/v2/payroll/reports/comparison`, `GET /api/v2/payroll/reports/{reportKey}`, `POST /api/v2/payroll/reports/{reportKey}/export`, and `GET /api/v2/payroll/reports/exports/{exportId}/download`; check each route’s authorization in the API mapping and backend enforcement.

### Errors and integration gate

Expect standard FastAPI validation/authorization responses (400/401/403/404/409/422 as applicable); payroll domain errors use structured exception responses. Handle response bodies, never rely only on status text. Confirm precise per-route error codes from `PAYROLL_API_MAPPING.md` and schemas before shipping. Global OpenAPI generation currently fails on four unrelated wellness route annotations, and frontend contract/type generation therefore remains blocked.

- **Finding FE-01:** Frontend source and build unavailable. Root cause: frontend repository not present. Modified files: none. Evidence: workspace contents. Remaining risks: UI permissions, lifecycle, exception actions, mark-paid evidence, reports, download handling, and build are unverified. **Status: BLOCKED.**
- **Finding PAY-01:** Empty mark-paid incompatibility. Root cause: frontend request omits reconciliation evidence. Backend schema: `app/schemas/payroll_v2/runs.py::PayrollRunMarkPaidRequest`. Backend reconciliation tests pass; frontend behavior is unavailable. **Status: BLOCKED pending frontend integration.**
