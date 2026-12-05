# OFC360 Payroll RBAC & Authorization Matrix

## Verification Addendum — 2026-12-05

The 15 core granular permissions and role mappings remain documented below and are defined in `app/api/payroll/permissions.py`. Current focused PostgreSQL regression evidence includes the RBAC suites and passed within the 158-test run. P-03 remains backend verified within those covered routes; this does not claim a new exhaustive route-by-route authorization audit. Frontend gating is not a security boundary: the backend remains authoritative and tenant scoped. Global OpenAPI generation remains blocked by unrelated wellness forward references.

> **Enforcement Architecture**: [`app/api/payroll/permissions.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/payroll/permissions.py)  
> **Discovery Endpoint**: `GET /api/v2/payroll/me/permissions` ([`app/api/v2/payroll/router.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/router.py#L39))

---

## 1. Granular Permission Identifiers (15 Core + 3 Specialized Scopes)

All tenant payroll routes are **deny-by-default**: requests without verified JWT claims return `401 Unauthorized`; missing permission or cross-tenant/IDOR/maker-checker violations return `403 Forbidden`.

| # | Permission Constant | Permission String | Purpose |
| :---: | :--- | :--- | :--- |
| 1 | `PAYROLL_READ` | `payroll.read` | Read org payroll runs, dashboards, periods, cycles, employee listings |
| 2 | `PAYROLL_CALCULATE` | `payroll.calculate` | Execute or retry synchronous/async payroll calculations |
| 3 | `PAYROLL_VALIDATE` | `payroll.validate` | Trigger run pre-checks, inspect and resolve validation exceptions |
| 4 | `PAYROLL_PROCESS` | `payroll.process` | Create/manage runs, periods, variable inputs, submit runs for review |
| 5 | `PAYROLL_REVIEW` | `payroll.review` | Review runs/exceptions, send back or reject pre-approval runs |
| 6 | `PAYROLL_APPROVE` | `payroll.approve` | Approve reviewed payroll runs, compensation revisions, variable inputs, payment batches |
| 7 | `PAYROLL_FINALIZE` | `payroll.finalize` | Finalize and lock approved payroll runs, cycles, GL mappings |
| 8 | `PAYROLL_PAYMENT_INITIATE` | `payroll.payment.initiate` | Create payment batches, generate bank files, submit disbursement requests |
| 9 | `PAYROLL_PAYMENT_RECONCILE` | `payroll.payment.reconcile` | Reconcile verified bank UTRs/evidence, mark runs/batches/FnF PAID |
| 10 | `PAYROLL_REPORTS` | `payroll.reports` | Access statutory returns (PF/ESI/PT/LWF/Form 138/130), accounting & payroll registers |
| 11 | `PAYROLL_PAYSLIP_SELF` | `payroll.payslip.self` | View and download **own** compensation, payslips, provision slips, YTD |
| 12 | `PAYROLL_SETTINGS_MANAGE` | `payroll.settings.manage` | Configure statutory rules, tax rules, bank accounts, templates, payroll/security settings |
| 13 | `PAYROLL_SALARY_MANAGE` | `payroll.salary.manage` | Manage CTC structures, salary assignments, bulk import, create compensation revisions |
| 14 | `PAYROLL_FNF_MANAGE` | `payroll.fnf.manage` | Create, calculate, and submit Full & Final settlements for review |
| 15 | `PAYROLL_FNF_APPROVE` | `payroll.fnf.approve` | Approve, reject, finalize, and confirm FnF payments (with maker-checker) |
| — | `PAYROLL_LOCK_ATTENDANCE` | `payroll:lock_attendance` | Lock payroll cycle attendance inputs |
| — | `PAYROLL_UNLOCK_ATTENDANCE` | `payroll:unlock_attendance` | Unlock payroll cycle attendance inputs |
| — | `PAYROLL_PLATFORM_METRICS` | `payroll.platform.metrics` | Guarded via `require_platform_super_admin_metrics` (redacted platform counts only) |

---

## 2. Default Role-to-Permission Matrix (`ROLE_DEFAULT_PAYROLL_PERMISSIONS`)

| Permission | Org Owner / Admin / CEO | HR Admin / HR Manager / CHRO | Payroll Admin | Finance Admin / CFO / Executive | COO | Manager / Lead | Employee / Intern | IT Admin / SysAdmin | Super Admin (Platform) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `payroll.read` | Allow | Allow | Allow | Allow | Allow | Deny* | Deny | Deny | **BLOCKED (403)** |
| `payroll.calculate` | Allow | Allow | Allow | Deny | Deny | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll.validate` | Allow | Allow | Allow | Deny | Deny | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll.process` | Allow | Allow | Allow | Deny | Deny | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll.review` | Allow | Allow | Allow | Allow | Allow | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll.approve` | Allow** | Deny | Deny | Allow** | Deny | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll.finalize` | Allow** | Deny | Deny | Allow** | Deny | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll.payment.initiate` | Allow | Deny | Deny | Allow | Deny | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll.payment.reconcile` | Allow** | Deny | Deny | Allow** | Deny | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll.reports` | Allow | Allow | Allow | Allow | Allow | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll.payslip.self` | Allow | Allow | Allow | Allow | Allow | Own Only | Own Only | Deny | **BLOCKED (403)** |
| `payroll.settings.manage` | Allow | Allow | Deny | Deny | Deny | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll.salary.manage` | Allow | Allow | Allow | Deny | Deny | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll.fnf.manage` | Allow | Allow | Allow | Deny | Deny | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll.fnf.approve` | Allow** | Deny | Deny | Allow** | Deny | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll:lock_attendance` | Allow | Allow | Allow | Deny | Deny | Deny | Deny | Deny | **BLOCKED (403)** |
| `payroll:unlock_attendance` | Allow | Allow | Deny | Deny | Deny | Deny | Deny | Deny | **BLOCKED (403)** |
| `/platform/metrics` | Deny (403) | Deny (403) | Deny (403) | Deny (403) | Deny (403) | Deny (403) | Deny (403) | Deny (403) | **Allow (Redacted Counts)** |

\* **Manager Payslip Exception Policy**: Managers receive only `payroll.payslip.self` by default (`1` permission) and are denied confidential salaries, org runs, and other employees' payslips (`403`) unless **both** company settings explicitly enable `hr_settings.allow_manager_payslip_access` (or `payslip_settings.allow_manager_payslip_access`) **and** explicit token claims include `payroll:view_payslips` / `payroll:manage_payslips` / `payroll.read`.  
\*\* **Dual-Control Maker-Checker**: Even when a role holds `payroll.approve`, `payroll.finalize`, `payroll.payment.reconcile`, or `payroll.fnf.approve`, [`enforce_maker_checker`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/payroll/permissions.py#L434-L523) enforces `approver_id not in maker_ids` across Payroll Runs, PayCycles, Payment Batches, FnF Settlements, and Compensation Revisions (`403 MAKER_CHECKER_VIOLATION`), logged persistently to `payroll_audit_logs`.

*(CTO, CMO, CLO, CISO, and CIO default strictly to `["payroll.payslip.self"]` — self-only payslip access.)*

---

## 3. Defense-in-Depth Controls Enforced in Backend Services

1. **Super Admin Tenant Firewall**: [`_reject_super_admin`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/payroll/permissions.py#L174-L181) blocks `RoleEnum.SUPER_ADMIN` from every tenant payroll, compensation, bank account, payslip, and FnF endpoint (`403`). [`require_platform_super_admin_metrics`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/payroll/permissions.py#L267-L274) restricts `/api/v2/payroll/platform/metrics` strictly to the official Super Admin identity (`OFFICIAL_SUPER_ADMIN_EMAIL`) and returns only non-financial aggregate counts (`total_organizations`, `total_payroll_runs`, `finalized_payroll_runs`, `paid_payroll_runs`, `total_payslips_issued`).
2. **Wildcard Token Escalation Guard**: `resolve_payroll_permissions` and `_has_explicit_permission` block `*` / `payroll:*` token inflation for `it_admin`, `manager`, `employee`, and `intern` roles ([`permissions.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/payroll/permissions.py#L230-L234)).
3. **Tenant & Object-Level IDOR Protection**: Every query scopes by `_require_tenant_id(claims)` (`company_id` UUID from verified JWT) plus [`_authorize_employee_scope`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/employee_payroll.py#L50-L108) for self-service endpoints; accessing another employee or another tenant's employee/run returns `403` or `404`.
4. **Privilege-Separation Highlights**:
   - `FINANCE_ADMIN` cannot create employee salary structures or compensation revisions (`POST /api/v2/payroll/employees/{employeeId}/compensation/revisions` strictly requires `PAYROLL_SALARY_MANAGE` -> `403`).
   - `IT_ADMIN` and aliases (`itadmin`, `it`, `tech_admin`, `system_admin`, `sysadmin`, etc.) have `_EMPTY_PERMISSIONS` (`[]`, `0` permissions).
