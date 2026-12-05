# OFC360 Payroll PostgreSQL Performance Report

## Finding PERF-01 — Synthetic scale and financial reconciliation

- **Root cause:** Prior release evidence needed a corrected PostgreSQL run with maker/checker identities and an independent day-count oracle.
- **Modified files:** `scripts/payroll_engine_stress.py` (synthetic verification harness only); `scripts/payroll_disposable_pg.py` (disposable DB allowlist).
- **Environment:** Local disposable PostgreSQL 18, loopback port 55441, Python 3.14, asyncpg, concurrency 4, batch size 100, one repeat. This is not production hardware or a production-like network topology.
- **Evidence:** `verification/payroll-pg-20261115/pg-10k-corrected-20261205-results/summary.json`: 10,000 logical scenarios passed, 0 failed; 222 payroll runs passed; engine elapsed 166.024 sec (60.232 evaluations/sec); 12 annual CTC months summed to 10,000,007 paise with zero variance. Wrapper exit code 0, total wrapper elapsed 221.601 sec.
- **Remaining risks:** No multi-repeat confidence interval, production hardware baseline, database size/retention model, peak concurrency target, latency percentile, bank provider, or exit/FnF simulation. Benchmark deductions use configured application rules and do not certify legal accuracy.
- **Status:** FIXED for harness correctness; production capacity NOT VERIFIED.

## Finding PERF-02 — ORM schema parity

- **Root cause:** Payroll/exit index metadata omitted existing indexes and exit reason width did not accommodate verified usage.
- **Modified files:** `app/models/payroll_models.py`, `app/models/exit.py`, `alembic/versions/20261205100000_expand_employee_exit_reason.py`.
- **Evidence:** Payroll-dependent differences were resolved; historical upgrade and fresh upgrade/downgrade/re-upgrade passed. Global parity still reports 19 non-payroll differences.
- **Remaining risks:** Global parity gate is not clean.
- **Status:** FIXED (payroll scope); global schema parity BLOCKED.
