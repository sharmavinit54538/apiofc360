# Exit Management Fix Report

## Revalidation update — 2026-12-04

The earlier report is superseded where it describes six unresolved exit-suite failures. The latest `python -m pytest app/tests/test_exit_management.py -q --tb=short` run passed **46 tests** (exit code 0); `py_compile` passed for the changed API, service, repository, and test modules. The six earlier failures were investigated individually: anonymous FnF download correctly raised the app's `UnauthorizedException` and its test now expects that; cross-tenant FnF download gained a defensive returned-settlement company check; the fake-paid-state test now mocks the preview-calculation boundary and verifies server-computed amounts; notice-days and pending-salary tests now use corrected DB fixtures (the latter isolates prior unpaid runs by marking the current period paid); and the HR-initiation mock now includes the real optional contact fields. These are test and defensive-backend corrections, not evidence of a live database deployment.

Related integration command `python -m pytest tests/test_fnf_and_gratuity.py tests/test_payroll_postgres_concurrency.py tests/test_auth_employee_login_lifecycle.py tests/test_asset_release_security.py tests/test_document_preview_and_recovery.py -q --tb=short` did **not** pass: 8 failed, 5 passed, 8 skipped, 15 errors. The FnF integration failure is a test-database schema mismatch (`compensations.effective_to` absent); auth lifecycle fixtures collide on unique phone `9876501234`; asset/document setup requires the disposable asset verification runner. Alembic inspection found two heads (`20261204100001` and `20261204120000`) while the checked test DB reported only `20261204100001`; no migration was applied. Postgres concurrency checks were skipped because the required runner was not enabled.

The original six failure roots are preserved in `EXIT_MANAGEMENT_TEST_RESULTS.md`. Remaining release risks: post-notice mutations do not consistently advance every FSM stage; legacy exit FnF and payroll v2 Full & Final use separate IDs and are not fully reconciled; completion requires fully paid FnF; asset-return API supports only PENDING/RETURNED; no frontend source is present. No production data was used and nothing was deployed.

Date: 2026-12-04 (Asia/Kolkata)

## Scope and result

The request lists workflow risk areas and 46 regression scenarios, but gives no numbered inventory of prior audit findings. A defensible total of previously reported issues cannot be computed. This review revalidated backend paths in this checkout. No React/TypeScript application files are present, so frontend changes and checks were not possible.

Status: partial backend remediation; production acceptance criteria are not met. No production data was changed and nothing was deployed.

## Confirmed findings and fixes

| ID | Root cause | Change | Verification |
|---|---|---|---|
| EX-01 | Some exit detail/action routes treated super_admin as a tenant operational role and bypassed company matching. | app/api/exits.py now rejects Super Admin, missing tenant, and mismatched tenant in those checks; route allowlists no longer include Super Admin. | Existing suite lacks complete RBAC coverage; suite has six failures. |
| EX-02 | HR exit service explicitly admitted platform Super Admin. | app/services/exit_service.py now permits hr_admin only and checks that target and actor employee belong to the same organization. | Existing HR initiation test has an incomplete MockEmployee fixture. |
| EX-03 | FnF update accepted client financial components and recalculated only when all supplied values summed to zero. | submit_fnf now always derives stored amounts and breakup from FnfCalculationService preview. | Current test fixture assumes the old client amount path; no database-backed calculation proof. |
| EX-04 | Payment route wording could be read as actual bank disbursement and separate UTR was optional. | Service requires reference and UTR, rejects future payment dates, locks settlement row, and records a manual-reconciliation audit action. API response says reconciliation was recorded. | No real payment initiated. This remains an authorized manual reconciliation workflow, not provider verification. |

## Already present and revalidated

- Dedicated exit APIs exist in app/api/exits.py for resignation, HR initiation, personal request, withdrawal, approval, notice, KT, assets, clearance, interview, FnF, documents, and completion.
- app/core/rbac.py require_tenant_admin rejects Super Admin and requires tenant context for those routes.
- Exit repository methods support optional company filters; route paths also check object tenant before sensitive operations.
- complete_exit checks KT, assigned assets, department clearance, and paid FnF, then updates employee/user activity and calls refresh/access token revocation services. Tests mock those dependencies; this is not integration proof.
- FnF calculator uses Decimal/paise and payroll inputs; calculations and statutory behavior still need authoritative integration validation.

## Remaining issues and limitations

- Frontend is absent: API consumers, hooks, mock data, false-success behavior, cache invalidation, and TS contracts remain unreviewed.
- No full two-tenant integration, concurrency, payment evidence, secure document access, or session revocation integration test was run.
- Service/repository operations generally accept unscoped IDs and rely on route authorization; explicit tenant context should be propagated to internal callers.
- Exit tests have six failures; details in EXIT_MANAGEMENT_TEST_RESULTS.md.
- No migration was created; existing DB constraints and production migration state were not validated.
- Statutory/legal calculation accuracy and organization policy were not independently verified against authoritative sources.

## Files changed

- app/api/exits.py
- app/repositories/exit_repository.py
- app/services/exit_service.py

No frontend files, migrations, or production data were modified. No API was created. Existing endpoint mapping is in EXIT_MANAGEMENT_API_MAPPING.md. Deployment prerequisites are in EXIT_MANAGEMENT_DEPLOYMENT_CHECKLIST.md.
