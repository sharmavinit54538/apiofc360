# Regression test results

Run from repository root using `.venv-payroll-verify/Scripts/python.exe -m pytest` on Windows.

| Command | Result |
|---|---|
| `python -m compileall -q app/attendance/services/shift_management_service.py app/attendance/routers/shifts.py alembic/versions/20261209100000_shift_pending_overlap_guard.py` | Passed |
| `pytest -q tests/test_shift_request_intervals.py tests/test_alembic_single_head.py --tb=short` | 7 passed |
| `pytest -q tests/test_shifts_rosters_holidays_hardening.py -k test_shifts_module_hardening --tb=short` | Initial sandbox run: fixture setup error, `initdb.exe` exit 1. Elevated run found blocked `btree_gist.dll`; migration revised; final retry pending |

The disposable PostgreSQL fixture failure is not a product test pass. No dependent module regression suite has been completed.
