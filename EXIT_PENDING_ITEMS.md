# OFC360 Exit Management Pending Items

1. Fix the 3 pre-existing failures in `app/tests/test_exit_management.py`:
   - `test_submit_fnf_sets_pending`
   - `test_notice_days_from_attendance_not_calendar`
   - `test_pending_salary_from_unpaid_runs`
2. Execute live PostgreSQL concurrency and migration tests against an authorized disposable database.
3. Execute live Redis/Celery token revocation and scheduled offboarding tests.
4. Complete verification for E35 (Exit Interviewer) and E36 (Exit Interview policy validation).
