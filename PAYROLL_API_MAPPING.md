# OFC360 Payroll & FnF API Mapping (`563` Verified Routes)

## Verification Addendum — 2026-12-05

Route/schema detail below remains the repository mapping; this addendum records current release limits. Payroll backend regression suites passed as recorded in `PAYROLL_REGRESSION_TEST_RESULTS.md`. The frontend source repository is not present, so no UI integration/build verification was possible. In particular, the mark-paid endpoint accepts an optional `PayrollRunMarkPaidRequest` body (`app/schemas/payroll_v2/runs.py`); a frontend that sends an empty body cannot provide the evidence required for manual bank reconciliation and will not satisfy payment reconciliation. Do not treat an HTTP success from a legacy path as bank settlement evidence. Current full OpenAPI document generation is blocked by four unrelated wellness route unresolved `AsyncSession` annotations; payroll route schemas were exercised by the focused payroll tests.

> **Source of Truth**: Extracted directly from the live FastAPI `APIRoute` table (`app.main:app`, `extract_api_rbac.py`, `task-1871`, `task-2072`).  
> **Schema Safety**: Verified zero unresolved Pydantic `MockValSer` validators across all payroll & exit route body/query/path dependencies (`task-1717`).  
> **V1 vs V2 Parity (P-02)**: Both `/api/v1/payroll/*` and `/api/v2/payroll/*` execute the same centralized [`PayrollRunService`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/run_service.py), [`PayrollProcessingService`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/payroll/services/payroll_processing_service.py), [`PayrollRunStateMachine`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/state_machine.py#L57), [`PayCycleStateMachine`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/state_machine.py#L96), and [`FullAndFinalService`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/full_and_final_service.py).

---

## 1. Registered Route Distribution (`563` Total Registered Entries)

| Route Prefix Group | Route Entries | Primary Modules |
| :--- | :---: | :--- |
| `/api/v1/payroll` | `265` | [`app/api/v1/payroll/router.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v1/payroll/router.py) + 23 domain routers in `app/api/payroll/routes/` (some mounted with both legacy/alias prefixes) |
| `/api/v2/payroll` | `223` | [`app/api/v2/payroll/router.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/router.py) + 15 V2 sub-routers |
| `/api/v1/exits` | `23` | [`app/api/exits.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/exits.py) (primary Exit & FnF lifecycle) |
| `/api/v1/offboarding/exits` | `23` | [`app/api/exits.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/exits.py) (offboarding alias prefix) |
| `/api/v2/exits` | `4` | [`app/api/v2/fnf_workflow_api.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/fnf_workflow_api.py) |
| `/api/v1/ai/payroll`, `/api/v1/ai-hub/payroll-insights`, `/api/v1/settings/payroll`, `/api/v1/exports/payroll`, `/api/v1/analytics/payroll`, `/api/v2/autopilot/payroll/status`, `/api/v2/reports/analytics/payroll-cost`, `/api/v1/ai/analytics/payroll-trend` | `25` | `app/api/v1/ai_payroll.py`, `app/api/v1/ai_hub/payroll_insights.py`, `app/routers/settings.py`, `app/api/exports.py`, `app/routers/analytics.py`, `app/api/v2/autopilot.py`, `app/api/v2/reports_api.py`, `app/api/v1/analytics_center.py` |
| **Total** | **`563`** | **Zero `MockValSer` schema errors** |

---

## 2. Core Payroll Run Lifecycle & Parity Mapping (V1 vs V2)

All lifecycle endpoints enforce `_require_payroll_permission(...)`, `_require_tenant_id(claims)`, fail-closed `_reject_super_admin`, and state transitions in `PayrollRunStateMachine`.

| Stage / Action | V1 Endpoint | V2 Endpoint | Required Permission(s) | Backend Enforcements |
| :--- | :--- | :--- | :--- | :--- |
| **Create Period** | `POST /api/v1/payroll/periods` | `POST /api/v2/payroll/periods` *(via cycles/periods)* | `payroll.process`, `payroll.calculate` | Tenant isolation |
| **Create Run** | `POST /api/v1/payroll/run` | `POST /api/v2/payroll/runs` | `payroll.calculate`, `payroll.process` | Duplicate active period run blocked (`409`) |
| **Validate Run** | `GET /api/v1/payroll/runs/{runId}/validation` | `POST /api/v2/payroll/runs/{runId}/validate`, `/revalidate`, `GET /validation`, `/validation-issues` | `payroll.validate` (POST) / `payroll.read` (GET) | `DRAFT` / `REJECTED` / `FAILED -> VALIDATED` when zero blocking errors |
| **Exceptions Queue (P-13)** | `GET /api/v1/payroll/runs/{runId}/exceptions` | `GET /api/v2/payroll/runs/{runId}/exceptions` | `payroll.read`, `payroll.validate`, `payroll.review` | Persisted `PayrollValidationException` list |
| **Resolve Exception (P-13)** | `POST /api/v1/payroll/runs/{runId}/exceptions/{exceptionId}/resolve` | `POST /api/v2/payroll/runs/{runId}/exceptions/{exceptionId}/resolve` | `payroll.validate`, `payroll.review` | Audited exception resolution (`RESOLVED`/`ACKNOWLEDGED`/`IGNORED`) |
| **Calculate / Process** | `POST /api/v1/payroll/salary-processing/run` | `POST /api/v2/payroll/runs/{runId}/calculate`, `POST /process` | `payroll.calculate`, `payroll.process` | Must be `VALIDATED`; PG `SELECT FOR UPDATE` + crash lease; O(1) bulk preload |
| **Recalculate / Retry** | `POST /api/v1/payroll/runs/{runId}/retry` | `POST /api/v2/payroll/runs/{runId}/recalculate`, `POST /retry` | `payroll.calculate`, `payroll.process` | Blocked (`409`) if `APPROVED` / `FINALIZED` / `LOCKED` / `PAID` |
| **Submit for Review** | `POST /api/v1/payroll/runs/{runId}/submit-for-review` | `POST /api/v2/payroll/runs/{runId}/submit-for-review`, `/submit`, `/submit-for-approval` | `payroll.process`, `payroll.review` | `PROCESSED -> UNDER_REVIEW` |
| **Reject / Send Back** | `POST /api/v1/payroll/runs/{runId}/reject` | `POST /api/v2/payroll/runs/{runId}/reject`, `/send-back` | `payroll.review`, `payroll.approve` | Mandatory reason; moves to `REJECTED`/`DRAFT`; blocked if finalized |
| **Approve Run** | `POST /api/v1/payroll/runs/{runId}/approve` | `POST /api/v2/payroll/runs/{runId}/approve` | `payroll.approve` | `UNDER_REVIEW -> APPROVED`; maker-checker dual control (`403` self-approve) |
| **Finalize / Lock Run** | `POST /api/v1/payroll/runs/{runId}/finalize` | `POST /api/v2/payroll/runs/{runId}/finalize`, `/lock` | `payroll.finalize` | `APPROVED -> LOCKED`/`FINALIZED`; freezes `VariableInput` (`is_locked=True`) & rows |
| **Mark Paid / Reconcile** | `POST /api/v1/payroll/runs/{runId}/mark-paid` | `POST /api/v2/payroll/runs/{runId}/mark-paid`, `/pay` | `payroll.payment.reconcile` | Verified batch/manual bank UTR + evidence + exact paise + `Idempotency-Key` |

---

## 3. V2 Domain Routers Summary (`223` Routes)

| Router Module | File | Key Endpoint Paths & Permissions |
| :--- | :--- | :--- |
| **Root & Platform** | [`app/api/v2/payroll/router.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/router.py) | `GET /me/permissions` (P-13 capability discovery), `GET /platform/metrics` (Super Admin redacted aggregate counts only) |
| **Runs** | [`app/api/v2/payroll/runs.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/runs.py) | `/runs/*`, `/runs/{runId}/parallel-compare`, `/runs/{runId}/payment-batches`, `/runs/{runId}/payslips/generate`, `/entities/*` |
| **Payment Batches** | [`app/api/v2/payroll/payment_batches.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/payment_batches.py) | `GET/POST/PATCH/DELETE /payment-batches/*`, `/submit-for-approval`, `/approve`, `/reject`, `/bank-file`, `/bank-response/preview|apply`, `/reconcile`, `/record-results`, `/items/{itemId}/hold|release|retry`, `/retry-failed` |
| **Full & Final (Payroll V2)** | [`app/api/v2/payroll/full_and_final.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/full_and_final.py) | `GET/POST /full-and-final`, `/{fnfId}/calculate`, `/submit-for-review`, `/approve`, `/reject`, `/finalize`, `/initiate-payment`, `/confirm-payment`, `/settle`, `/statement/download` |
| **Payslips** | [`app/api/v2/payroll/payslips.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/payslips.py) | `/my-payslips`, `/my-payslips/{runId}/download`, `/my-provision-slips`, `/me/ytd`, `/payslips/verify/{verificationToken}`, `/payslips/{payslipId}/pdf|signed-url|versions|email|generate`, `/payslips/bulk-generate|bulk-download`, `/payslips/settings`, `/provision-slips/{provisionSlipId}/pdf` |
| **Employee Payroll & Comp** | [`app/api/v2/payroll/employee_payroll.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/employee_payroll.py) & [`compensation.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/compensation.py) | `GET /employee/dashboard`, `/employee/provision-slips`, `GET /employees/{employeeId}/compensation|payslips`, `POST /employees/{employeeId}/compensation/revisions` (`payroll.salary.manage` only), `POST /employees/{employeeId}/reveal-bank-account`, `/compensations/*`, `/compensation/bulk-import/*`, `/compensation/revisions/{revisionId}/approve|reject` |
| **Variable Inputs** | [`app/api/v2/payroll/variable_inputs.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/variable_inputs.py) | `GET/POST /variable-inputs`, `/bulk-preview|apply`, `/{id}/approve|reject|cancel` |
| **Pay Components** | [`app/api/v2/payroll/pay_components.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/pay_components.py) | `GET/POST/PUT/DELETE /pay-components`, `/evaluate-formula`, `/seed-defaults` |
| **Pay Cycles & Attendance Lock** | [`app/api/v2/payroll/cycles.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/cycles.py) | `GET/POST /cycles`, `/{cycleId}/attendance-lock|unlock`, `/lock`, `/reopen`, `/void` |
| **Salary Processing** | [`app/api/v2/payroll/salary_processing.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/salary_processing.py) | `/salary-processing/*` (list, hero, kpis, approval-workflow, ai-insights, validations, analytics, run, submit-for-review, approve, rollback, recalculate, resolve-exception, auto-fix, batch-*, payslips, bank-transfer, export) |
| **Statutory Compliance** | [`app/api/v2/payroll/statutory.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/statutory.py) | `/statutory/config`, `/ca-signoff`, `/simulate`, `/summary`, `/pf-ecr`, `/pf-summary`, `/esi-return`, `/esi-challan`, `/lwf-summary`, `/form-138/*`, `/form-130/*`, `/tds/calculate`, `/tax-rules/*`, `/state-rules/*`, `/compliance-calendar`, `/filings/{due_date_id}/track`, `/challans/archive`, `/registers/{register_type}`, `/reports/{component}/download` |
| **Accounting, Bank & Reports** | [`accounting.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/accounting.py), [`company_bank.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/company_bank.py), [`reports.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/reports.py), [`dashboard.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/dashboard.py) | `/accounting-export`, `/gl-mappings`, `/journals/build|export`, `/expenses`, `/reconciliations`, `/company-bank-accounts`, `/reports/{reportKey}`, `/reports/comparison`, `/dashboard` |

---

## 4. V1 Legacy Routers & Exit / FnF Consolidation

- **V1 Payroll Modules** (`265` routes in `app/api/v1/payroll/router.py` + `app/api/payroll/routes/*.py`): `advances`, `allowances`, `analytics`, `approvals`, `bank_transfer`, `bonuses`, `compliance`, `compliance_full`, `components`, `copilot`, `dashboard`, `deductions`, `overtime`, `overtime_settings`, `payslips`, `pay_cycles`, `reimbursements`, `reports`, `salary_processing`, `salary_structure`, `security_settings`, `settings`, `tax`, `tax_settings`, `templates_full`. All legacy endpoints now enforce granular P-03 permissions, `_require_tenant_id`, Super Admin blocks, and shared V2 state machines (`PayCycleStateMachine` / `PayrollRunStateMachine`).
- **Exit / FnF Integration** (`46` `/api/v1/exits*` + `/api/v1/offboarding/exits*` routes in [`app/api/exits.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/exits.py) and `4` `/api/v2/exits*` routes in [`app/api/v2/fnf_workflow_api.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/fnf_workflow_api.py)):
  - `GET /exits/{id}/fnf-preview` (`PAYROLL_FNF_MANAGE`, `PAYROLL_FNF_APPROVE`, `PAYROLL_READ`)
  - `PATCH /exits/{id}/fnf` (`PAYROLL_FNF_MANAGE` — delegates calculation & creation to authoritative `FullAndFinalService`)
  - `POST /exits/{id}/fnf/confirm-payment` (`PAYROLL_PAYMENT_RECONCILE`, `PAYROLL_FNF_APPROVE` — verified UTR + maker-checker)
  - Legacy `FnFWorkflowService.settle_exit_fnf` raises `ValueError` in favor of `settle_payroll_fnf` (`FullAndFinalSettlement`).
