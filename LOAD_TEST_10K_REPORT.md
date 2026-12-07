# 10,000-Employee PostgreSQL Load Test Report

## Status: PASS (10,000 + 10,000 Mixed Statutory & Stress Scenarios Passed with 0 Failures)

Executed sequentially against disposable PostgreSQL 18 (`127.0.0.1:55441`, DB `payroll_verify_f0d28ca51a70`, driver `postgresql+asyncpg`) using [test_payroll_closeout_postgres.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_closeout_postgres.py) and [payroll_engine_stress.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/scripts/payroll_engine_stress.py).

## 1. Benchmark A — Single-Run 10,000-Employee Statutory Batch (`test_mixed_statutory_engine_benchmark`)

- **Command**: `OFC360_MIXED_COUNT=10000 pytest tests/test_payroll_closeout_postgres.py -k test_mixed_statutory_engine_benchmark -v`
- **Artifact**: [mixed-20261207T080318217172.json](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/verification/payroll-closeout/mixed-20261207T080318217172.json)
- **Result**: **`1 passed in 101.41s`** (`concurrency = 1`)
  - `employee_count`: **`10000`** (`profile_counts`: `{"0": 3334, "1": 3333, "2": 3333}`)
  - `setup_seconds`: **`17.628`**
  - `engine_seconds`: **`38.229`**
  - `employees_per_second`: **`261.579`**
  - `gross_paise`: **`18999300000`** (`₹18,99,93,000.00`)
  - `deductions_paise`: **`2490914900`** (`₹2,49,09,149.00`)
  - `net_paise`: **`16508385100`** (`₹16,50,83,851.00`, exact paise conservation: `gross - deductions == net`)

## 2. Benchmark B — 10,000-Scenario Multi-Run Concurrent Stress & Annual CTC Contract (`payroll_engine_stress.py`)

- **Command**: `python scripts/payroll_engine_stress.py --count 10000 --repeats 1 --batch-size 100 --concurrency 4 --output verification/payroll-stress-final`
- **Artifact**: [summary.json](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/verification/payroll-stress-final/summary.json) (`code_sha256`: `93c1248e496e005de9937a46dab0e396e3f0afe44930b956ecc586af0ea817c2`)
- **Result**:
  - `logical_scenarios`: **`10000`** (`logical_scenarios_passed = 10000`, `logical_scenarios_failed = 0`)
  - `runs_passed`: **`222`** (with `concurrency = 4`, `batch_size = 100`)
  - `negative_rejections_and_recoveries`: **`100`**
  - `elapsed_seconds`: **`533.841`** (`530.32s` evaluation loop, **`18.732 evaluations/second`**)
  - **Coverage Breakdown**: `pf_paise = 7100`, `esi_paise = 4678`, `pt_paise = 2682`, `lwf_paise = 994`, `tds_paise = 143`, `full_lop = 2300`, `ordinary = 6700`, `pf_boundary = 400`, `one_paise_net = 250`, `zero_net = 250`, `negative = 100`
  - **12-Month Annual CTC Allocation Contract**: `annual_ctc_engine_months_passed = 12`, `allocated_ctc_paise = 10000007`, `annual_ctc_paise = 10000007`, `variance_rupees = "0.000000"` (`11 x ₹8,333.34 + 1 x ₹8,333.33`)

## 3. Observed Limitations

- Benchmark A tests a single statutory run with synthetic salary profiles and zero TDS/loans/bank settlement; Benchmark B tests synthetic proration/LOP/boundaries/revisions/annual CTC allocation without full exit FnF or external PSP calls. Both validate PostgreSQL engine scaling, integer paise precision, negative-net rollback recovery, and concurrent locking cleanly.
