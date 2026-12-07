# OFC360 Exit Management Deployment Checklist

- [ ] Resolve `AUD-01`: Sync disposable/staging PostgreSQL schema to `20261207100001 (head)`
- [ ] Resolve `AUD-02`: Fix `legacy_projection.other_deductions` in `submit_fnf`
- [ ] Resolve `AUD-03`: Fix `MockEmployeeAttendance` in `test_exit_management.py`
- [ ] Resolve `AUD-04`: Fix `calculate_fnf_preview` `gross_earnings_paise` for unpaid runs
- [ ] Resolve `AUD-06`: Run live Redis + Celery token revocation tests
- [ ] Resolve `AUD-07`: Run Frontend E2E tests
- [ ] Resolve `AUD-08`: Run performance & concurrency benchmarks
