# OFC360 Payroll — Linux Load & Stress Test Report

- **Script:** `scripts/payroll_engine_stress.py --seed 36020261114`
- **Database:** PostgreSQL `18.7` (`127.0.0.1:55432`, `payroll_verify_f0d28ca51a70`)
- **Hardware:** Intel Core i7-8650U (8 vCPUs @ 1.90GHz), 15 GiB RAM

| Scenarios | Evaluations (`repeats=2`) | Runs Passed | Engine Elapsed (s) | Throughput (eval/s) | Max RSS (MB) | Failed | Annual CTC Variance |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 100 | 200 | 6 | 9.569 | 20.901 | 244.4 | 0 | `0.000000` |
| 1,000 | 2,000 | 72 | 49.607 | 40.317 | 274.1 | 0 | `0.000000` |
| 5,000 | 10,000 | 256 | 223.95 | 44.653 | 304.9 | 0 | `0.000000` |
| 10,000 | 20,000 | 444 | 442.248 | 45.224 | 324.0 | 0 | `0.000000` |

## Notes
- `10,000` logical scenarios = `20,000` employee evaluations (`repeats=2` for determinism/idempotency) across `444` persisted payroll runs, including `200` negative-net rejections/recoveries, PF wage boundaries (`15k/20k/25k/30k`), TDS FY boundary (`2026-03-31` / `2026-04-01`), zero-net, and one-paise-net edge cases.
- Difference vs. prior 38.229s single-pass benchmark: `payroll_engine_stress.py` here executed `20,000` full DB-persisted evaluations (`repeats=2` across 444 runs) on mobile i7-8650U hardware with `0` failures and `0.000000` variance.

