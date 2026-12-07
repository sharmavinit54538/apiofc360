# OFC360 Payroll Frontend Integration Handoff

## Status: BLOCKED — Frontend Repository Unavailable

No React, TypeScript, TanStack Start, or Vite frontend repository is present under `c:\Users\Dell\OneDrive\Desktop\ofcb`; no frontend files were modified or built. Use the verified backend routes and Pydantic schemas documented below and in `PAYROLL_API_MAPPING.md` as the contract source.

### 1. OpenAPI & Route Registration Status

- **Global & Payroll v2 OpenAPI Verified**:
  - `create_app().openapi()` succeeds cleanly (`2,014` global paths, `1,603` schemas, zero `ForwardRef`, `211` `/api/v2/payroll` paths, `213` `/api/v1/payroll` paths; see [`PAYROLL_OPENAPI_VERIFICATION_REPORT.md`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/PAYROLL_OPENAPI_VERIFICATION_REPORT.md)).

### 2. Permissions and Role Defaults

The 15 core permissions are `payroll.read`, `payroll.calculate`, `payroll.validate`, `payroll.process`, `payroll.review`, `payroll.approve`, `payroll.finalize`, `payroll.payment.initiate`, `payroll.payment.reconcile`, `payroll.reports`, `payroll.payslip.self`, `payroll.settings.manage`, `payroll.salary.manage`, `payroll.fnf.manage`, and `payroll.fnf.approve`. Query `GET /api/v2/payroll/me/permissions` at runtime; backend RBAC remains authoritative.

### 3. New & Verified Statutory Compliance & Return Routes (`/api/v2/payroll/statutory/*`)

- **Configuration & CA Sign-off**:
  - `GET /PUT /PATCH /api/v2/payroll/statutory/config`
  - `POST /api/v2/payroll/statutory/ca-signoff` (clears CA validation gates with `certificate_ref`, `formula_version`, `scopes`, `remarks`)
  - `PUT /api/v2/payroll/statutory/state-rules/{state}` & `POST /state-rules/seed`
  - `PUT /api/v2/payroll/statutory/tax-rules/{financial_year}/{regime}`
- **Employee Statutory Onboarding & Authorizations (Tasks 06–08)**:
  - `POST /api/v2/payroll/statutory/form11/{employee_id}` (EPFO Form 11 declaration & verification status)
  - `POST /api/v2/payroll/statutory/international-worker/{employee_id}` (IW SSA / CoC & legal review status)
  - `POST /api/v2/payroll/statutory/higher-pension/{employee_id}` (EPF/EPS joint option consent, employer approval, EPFO approval & duplicate `409` guard)
  - `PATCH /api/v2/payroll/statutory/employee-pf/{employee_id}` & `GET /uan-validation`
  - Ensure onboarding forms collect required state/municipality/demographics (e.g., MH `gender`, TN ULB `municipality_code` among 10 corporations, LWF `establishment_type`/`sub_territory`, ESI `wage_basis`) so payroll calculation never hits fail-closed exceptions.
- **Draft / Export-Only Returns & Challan Tracking (Task 11)**:
  - `GET /api/v2/payroll/statutory/returns/pt?period_id=...&state=...&format=json|csv`
  - `GET /api/v2/payroll/statutory/returns/lwf?period_id=...&format=json|csv`
  - `GET /api/v2/payroll/statutory/pf-ecr` & `/pf-ecr/download`
  - `GET /api/v2/payroll/statutory/esi-return` & `/esi-challan`
  - `GET /api/v2/payroll/statutory/returns/tds-quarterly` (routes `FORM_24Q` `<= FY 2025-26` vs `FORM_138` `>= Tax Year 2026-27`)
  - `POST /api/v2/payroll/statutory/form-130/generate` & `/form-130/download` (Annual `FORM_16` vs `FORM_130`)
  - `GET /api/v2/payroll/statutory/returns/gratuity`
  - `POST /api/v2/payroll/statutory/challan/record` & `/challan/upload`, `GET /filing-calendar`, `GET /compliance-calendar`, `POST /filings/{due_date_id}/track`, `GET /challans/archive`

### 4. Lifecycle, Exceptions, FnF & Payment Batches

- **Run Lifecycle & Exceptions**:
  - `GET /api/v2/payroll/runs/{runId}/exceptions` and `POST /.../exceptions/{exceptionId}/resolve`.
  - `POST /api/v2/payroll/runs/{runId}/mark-paid` (`/pay`) requires manual payment/UTR reconciliation evidence (`PayrollRunMarkPaidRequest`); empty body must not be used to assert bank settlement.
  - Note: finalized/locked/paid cycles reject `reopen` / `unlock-attendance` (`HTTP 409`).
- **Full & Final & Gratuity Authorization**:
  - `/api/v2/payroll/full-and-final/{fnfId}` lifecycle (`calculate`, `submit-for-review`, `approve`, `authorize-gratuity`, `finalize`, `initiate-payment`, `confirm-payment`, `reject`, `settle`, `statement/download`). Finance gratuity authorization is separate from provisional FnF calculation.
- **Payment Batches & Bank-Feed Reconciliation**:
  - `/api/v2/payroll/payment-batches/{batchId}` (`validate`, `submit-for-approval`, `approve`, `reject`, `bank-file`, `bank-response/preview`, `bank-response/apply`, `reconcile`, `retry-failed`, `items/{itemId}/hold|release|retry`). Salary disbursement uses **bank-file workflow only** (`GET /api/v2/payroll/payment-batches/capabilities` returns `BANK_FILE`); direct PSP disbursement/webhooks have been retired (`NOT APPLICABLE`).
