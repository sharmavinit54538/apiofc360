# L02 concurrency test results

No real PostgreSQL concurrency test was run. The local configured database is `equnixsphere_prod`; it was not used for reproduction, migration, or test writes. Consequently database-level behavior, cross-worker idempotency, lock ordering under load, rollback, and migration downgrade remain unverified.

Executed: `python -m pytest tests/test_leave_occupancy_l02.py tests/test_leave_management_module.py::test_overlap_with_multiple_rows_does_not_raise -q` — **7 passed**. These are mocked occupancy semantics tests, not PostgreSQL locking tests.

Executed before the overlap test update: `python -m pytest tests/test_leave_management_module.py tests/test_leave_security_regressions.py -q` — **17 passed, 7 failed**. Five failures were in leave management tests with `AsyncMock` sessions not modeling the newer `assert_leave_unowned` ownership query; one was the old overlap query-shape assertion, since revised; one attendance test fixture lacked `leave.employee`. This suite was not rerun in full after the focused test update. No concurrency acceptance criterion is claimed as verified.
