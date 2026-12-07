# OFC360 Payroll Final Load, Concurrency & Capacity Report (Task 10)

- **Environment**: Local disposable PostgreSQL 18 (`127.0.0.1:55441`, `payroll_verify_f0d28ca51a70`, Alembic head `20261207100002`), Windows 11, Python 3.14.3, `asyncpg`.
- **Disclaimer**: Synthetic multi-profile benchmarks verify engine scalability, connection-pool stability, latency behavior, and exact paise reconciliation on local hardware. They do not substitute for full production-sized load testing under multi-node Linux containers and active Redis brokers.

## 1. Multi-Tier Single-Run Engine Benchmarks (`test_mixed_statutory_engine_benchmark`)

Executed sequentially across 100, 1,000, 5,000, and 10,000 employees on [`test_payroll_closeout_postgres.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_closeout_postgres.py#L64-L152) (3 mixed salary profiles, PF/ESI/PT/LWF active, integer-paise checks on every generated payslip vs `PayrollRun` totals):

| Tier (`OFC360_MIXED_COUNT`) | Engine Elapsed (s) | Throughput (emp/sec) | Setup Elapsed (s) | Gross (paise) | Deductions (paise) | Net Pay (paise) | Variance | Artifact |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **100** | `0.509 s` | `196.296` | `0.917 s` | `189,300,000` | `24,824,900` | `164,475,100` | `0` | [`mixed-20261207T100051251081.json`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/verification/payroll-closeout/mixed-20261207T100051251081.json) |
| **1,000** | `1.976 s` | `506.011` | `1.266 s` | `1,899,300,000` | `249,014,900` | `1,650,285,100` | `0` | [`mixed-20261207T100118677626.json`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/verification/payroll-closeout/mixed-20261207T100118677626.json) |
| **5,000** | `8.914 s` | `560.925` | `3.887 s` | `9,498,900,000` | `1,245,368,100` | `8,253,531,900` | `0` | [`mixed-20261207T100156485206.json`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/verification/payroll-closeout/mixed-20261207T100156485206.json) |
| **10,000** | **`15.974 s`** | **`626.017`** | `6.640 s` | `18,999,300,000` | `2,490,914,900` | `16,508,385,100` | `0` | [`mixed-20261207T100243949486.json`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/verification/payroll-closeout/mixed-20261207T100243949486.json) |

- **Regression Check vs Baseline**: Prompt baseline reported `38.229 s` (`261.579 emp/s`) at `10,000` employees. Current measured performance is **`15.974 s` (`626.017 emp/s`)** — **`2.39x` faster** with exact `0`-paise variance across all 10,000 employees.

## 2. Concurrent Multi-Tenant Calculation Benchmark (`8` Tenants × `250` = `2,000` Simultaneous Employees)

Artifact: [`concurrent-multi-tenant-benchmark.json`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/verification/payroll-closeout/concurrent-multi-tenant-benchmark.json) (SQLAlchemy async engine `pool_size=16, max_overflow=16`):

| Metric | Observed Value |
| :--- | :--- |
| **Concurrent Tenants** | `8` independent companies executing `execute_run_calculation` simultaneously |
| **Employees / Tenant** | `250` (`2,000` total payslips + run items generated concurrently) |
| **Wall Time** | **`3.45 s`** |
| **Aggregate Throughput** | **`579.762 employees/sec`** |
| **Per-Tenant Latency (Min / P50 / P95 / P99 / Max)** | `3,261.83 ms` / **`3,421.99 ms`** / **`3,442.46 ms`** / **`3,442.46 ms`** / `3,442.46 ms` |
| **Process Memory RSS (Start -> Peak)** | `422.82 MB` -> **`568.36 MB`** (`+145.54 MB` headroom across 8 concurrent pools) |
| **Peak Active PG Connections (`pg_stat_activity`)** | `9` active sessions |
| **Cross-Tenant & Financial Integrity** | `all_tenants_exact_paise_verified: true` (`250` payslips per tenant, exact `300,000,000` gross / `41,000,000` deductions / `259,000,000` net per tenant) |

## 3. Observations & Bottlenecks Identified

1. Throughput scales monotonically with batch size (`196.3 -> 506.0 -> 560.9 -> 626.0 emp/s`), confirming O(1) bulk preloading prevents N+1 query explosions.
2. Under 8 simultaneous runs, tight latency clustering (`P50 = 3,421.99 ms` vs `P99 = 3,442.46 ms`, spread `20.5 ms`) shows balanced asyncio concurrency with zero DB lock stalls or deadlocks.
3. Unexercised capacity scope: multi-worker distributed Celery queue saturation against live Redis cluster was NOT measured locally (`BLOCKED` due to missing Redis/Docker runtime).
