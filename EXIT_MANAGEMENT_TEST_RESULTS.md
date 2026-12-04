# Exit Management Test Results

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
