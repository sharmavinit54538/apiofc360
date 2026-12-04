# Exit Management Test Results

## Revalidation update — 2026-12-04

Latest focused result: `python -m pytest app/tests/test_exit_management.py -q --tb=short` — **46 passed in 2.73s**, exit code 0. The six historical failures below are resolved; their original causes are classified here:

1. `TestFnFDownloadAuthentication::test_anonymous_fnf_download_denied`: application raises `UnauthorizedException("Authentication required.")`; stale test expected FastAPI `HTTPException`/other exception types. Test expectation corrected; authorization behavior was already correct.
2. `...test_cross_tenant_fnf_download_denied`: route trusted tenant-scoped service lookup but did not validate a returned mocked settlement. Added a defensive company-ID check that returns 404.
3. `TestPreventFakePaidState::test_submit_fnf_sets_pending`: incomplete mock query sequence sent `MagicMock` monetary values into gratuity arithmetic (`TypeError` comparing MagicMocks). Fixture now patches the calculation boundary and verifies client amounts cannot override preview values.
4. `TestNoticeDaysCalculation::test_notice_days_from_attendance_not_calendar`: fixture returned `MagicMock` for employee compensation, causing `ValueError: Invalid monetary value ... basic_monthly` in FnF calculation. Table availability, employee/payroll results, and attendance scalar are now mocked at their actual query boundaries.
5. `TestPendingSalaryCalculation::test_pending_salary_from_unpaid_runs`: same fixture defect; after correcting it, current-month proration was also correctly included. Fixture now marks the current period paid to test only earlier unpaid runs.
6. `TestHRInitiatedExits::test_hr_initiate_termination`: `MockEmployee` omitted optional ORM contact attributes `personal_email`/phone; fixture now represents the model fields.

Changed relevant code paths include FnF returned-object tenant validation, authoritative server-side calculation and non-duplicated deduction mapping, tenant-scoped list/dashboard operations, narrower HR/manager/department permissions, payment reconciliation validation/locking, and guarded/idempotent completion. Focused compile check passed.

Related integration run: **8 failed, 5 passed, 8 skipped, 15 errors**. FnF integration cannot run against the present test DB because `compensations.effective_to` is missing (two Alembic heads were visible; no migration was applied). Auth tests encounter the fixture phone unique collision `9876501234`. Asset/document tests require the disposable verification runner and errored during setup. Eight Postgres concurrency tests were skipped because the runner was not enabled. These results do not establish a successful DB-backed or end-to-end regression run.

Executed: python -m pytest app/tests/test_exit_management.py -q

Result: 24 passed, 6 failed, exit code 1. Critical acceptance criteria are not met.

Failures reported:

1. TestFnFDownloadAuthentication::test_anonymous_fnf_download_denied — test expects FastAPI HTTPException; application raises UnauthorizedException through its application exception layer.
2. TestFnFDownloadAuthentication::test_cross_tenant_fnf_download_denied — test patches the settlement lookup and expects mocked cross-tenant data rejected; the route supplies tenant ID to the real service lookup. A database-backed test is still needed.
3. TestPreventFakePaidState::test_submit_fnf_sets_pending — fixture assumes prior client amount path and does not supply a payroll preview integration fixture.
4. TestNoticeDaysCalculation::test_notice_days_from_attendance_not_calendar — failed; root cause not investigated in this pass.
5. TestPendingSalaryCalculation::test_pending_salary_from_unpaid_runs — failed; root cause not investigated in this pass.
6. TestHRInitiatedExits::test_hr_initiate_termination — fixture MockEmployee lacks personal_email used by the service.

A focused rerun was interrupted after producing no output and is not counted. No frontend tests, integration tests, or real database tests were run. No tests were added in this pass.
