# Integration verification matrix

| Verification ID | Test scenario | Execution command | Result | Evidence | Status |
|---|---|---|---|---|---|
| ST-01 | PostgreSQL concurrency | `pytest -q tests/test_shifts_rosters_holidays_hardening.py` | Not completed | Disposable cluster fixture failed once at `initdb`; retry pending | BLOCKED |
| ST-02 | Attendance integration | `pytest -q tests/test_attendance_remediation_comprehensive.py` | Not run | — | OPEN |
| ST-03 | Night payroll | `pytest -q tests/test_payroll_remediation_comprehensive.py` | Not run | — | OPEN |
| ST-04 | Overtime | `pytest -q tests/test_payroll_lock_arrears_ot_parallel.py` | Not run | — | OPEN |
| ST-05 | Leave | `pytest -q tests/test_roster_complete_remediation.py` | Not run | — | OPEN |
| ST-06 | Holidays/weekly offs | `pytest -q tests/test_shifts_rosters_holidays_hardening.py` | Not completed | — | OPEN |
| ST-07 | Exit management | `pytest -q tests/test_roster_complete_remediation.py` | Not run | — | OPEN |
| ST-08 | Published roster | `pytest -q tests/test_roster_complete_remediation.py` | Not run | — | OPEN |
| ST-09 | Timezones/overnight | `pytest -q tests/test_shifts_rosters_holidays_hardening.py` | Not completed | — | OPEN |
| ST-10 | Tenant isolation | `pytest -q tests/test_roster_complete_remediation.py` | Not run | — | OPEN |
| ST-11 | Alembic migration | `python -m alembic heads` and disposable database upgrade | Head checked; upgrade not completed | Single head observed | OPEN |
| ST-12 | Bulk performance | Disposable PG benchmark at 100/1k/5k/10k | Not run | — | OPEN |
| ST-13 | Full regression | `pytest -q tests` | Not run | — | OPEN |
| ST-14 | Redis cache | Real Redis multiworker test | Not run | — | OPEN |
