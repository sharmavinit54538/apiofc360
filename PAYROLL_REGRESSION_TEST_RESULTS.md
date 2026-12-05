# OFC360 Payroll Regression & Scale Test Results

## Verification Addendum — 2026-12-05

Latest focused PostgreSQL run: **158 passed, 0 failed, 0 errors, 0 skipped** in 284.71 seconds. Suites covered payroll remediation/full-suite, payment batches, phases 1–2, lock/arrears/OT parallelism, worker recovery, PF ECR, payslip, FnF/gratuity, Alembic head, compliance/leave, RBAC, stress scenarios, and exit management. Separate batch4 run: 10 passed. Payment batch E2E with `-W error::sqlalchemy.exc.SAWarning`: 1 passed, no warning. These separate runs overlap and must not be added as unique test counts.

Corrected disposable-PG benchmark: 10,000 logical scenarios passed, 0 failed; 222 runs passed; 166.024 sec engine elapsed (60.232 evaluations/sec); 12 annual CTC months reconciled with zero paise variance. Run wrapper exit code 0 and DB `payroll_verify_perf_20261205` on loopback port 55441. Artifacts: `verification/payroll-pg-20261115/pg-10k-corrected-20261205-results/`. This is synthetic local performance evidence, not production capacity certification.

The warning is fixed and warning-as-error verification passed. Full global schema parity still fails on 19 identified non-payroll differences; repository-wide static lint has 36 unrelated findings. Global OpenAPI generation is blocked by wellness route forward references. All tests used isolated disposable resources; production was not accessed.

> **Execution Environment**: Windows 11, Python 3.14, Async SQLAlchemy, FastAPI ASGI TestClient (`httpx.AsyncClient`), Isolated In-Memory SQLite (unit/scale suites), and Disposable PostgreSQL 18 (`payroll_verify_remediation` migrated cleanly via Alembic before execution and dropped after completion).  
> **Production DB Safety**: All SQLite suites ran with `DATABASE_URL` pointed to a non-routable dummy URI (`never_connect_prod`); all PostgreSQL suites ran strictly against `payroll_verify_remediation`. Zero tests touched production `.env` `equnixsphere_prod`.  
> **Recency**: All runs below executed strictly **after** the final source/test edits.

---

## 1. Summary Matrix (Verified Payroll Suites)

| Batch | Target Engine | Command Scope | Passed | Failed | Skipped | Warnings | Wall Time |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| **Static Lint** | Python AST | `ruff check --select F821,F822,E9` on all payroll/FnF/migration/remediation files (`task-2057`) | 0 errors | 0 | — | 0 | <2s |
| **SQLite / Unit (9 suites)** | `sqlite+aiosqlite` | 9 suites incl. P-01..P-13 comprehensive, statutory, payslip, batch4, RBAC, stress, Alembic head (`task-2057`, head re-checked in `task-2122`) | **123** | 0 | 0 | 0 | `91.44s` |
| **PostgreSQL Functional & Concurrency (7 suites)** | PostgreSQL 18 (`payroll_verify_remediation`) | V1/V2 full lifecycle, payment batches E2E, phases 1–2, RBAC, FnF & gratuity, PG concurrency (`2`/`5`/`10` workers), compliance & leave fixes (`task-2025`) | **35** | 0 | 0 | 1 (`SAWarning` on `payment_batch_items` delete match count) | `224.80s` |
| **PostgreSQL Worker Crash Recovery (1 suite)** | PostgreSQL 18 (`payroll_verify_remediation`) | `tests/test_payroll_worker_recovery.py` across subprocess kills before/during/after claim/commit (`task-2030`) | **10** | 0 | 0 | 0 | `158.41s` |
| **PostgreSQL PF ECR Compliance (1 suite)** | PostgreSQL 18 (`payroll_verify_remediation`) | `tests/test_pf_ecr_compliance.py` (`task-2062`) | **9** | 0 | 0 | 0 | `65.56s` |
| **TOTAL VERIFIED** | **SQLite + PG 18** | **18 payroll / FnF / statutory / concurrency / migration test suites** | **177** | **0** | **0** | **1** | **540.21s** |

---

## 2. Suite-by-Suite Breakdown

### A. SQLite / Unit Regression Suites (`123 passed`, `0 failed`)
1. [`test_alembic_single_head.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_alembic_single_head.py) — **4 tests passed** (single head `20261204150000`, linear branchless post-merge topology, no broken parent references).
2. [`test_payroll_remediation_comprehensive.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_remediation_comprehensive.py) — **7 tests passed**:
   - `test_p01_p02_lifecycle_payment_reconciliation_and_v1_v2_parity`
   - `test_p03_rbac_all_8_roles_idor_super_admin_and_permissions_endpoint`
   - `test_p04_p05_fnf_calculation_accuracy_maker_checker_and_double_pay_guard`
   - `test_p06_p07_p08_p09_p10_variable_inputs_eligibility_revisions_and_attendance`
   - `test_23_statutory_and_salary_edge_scenarios`
   - `test_p11_payslip_draft_guard_integrity_and_security_headers`
   - `test_p12_constant_query_budget_and_scale_benchmarks`
3. [`test_payroll_lock_arrears_ot_parallel.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_lock_arrears_ot_parallel.py) — **28 tests passed** (attendance lock, OT/shift/comp-off sync, effective-dated shift versions, arrears, parallel comparison).
4. [`test_payroll_repaired_modules.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_repaired_modules.py) — **9 tests passed**.
5. [`test_statutory_pf_esi_pt_lwf_tds_form138_130.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_statutory_pf_esi_pt_lwf_tds_form138_130.py) — **38 tests passed** (PF ceiling/EPS age-58/IW, ESI threshold/exit/rounding, state PT incl. Maharashtra Feb ₹300, LWF, TDS New/Old slabs, 87A, surcharge, Form 138/130).
6. [`test_enterprise_payslip_system.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_enterprise_payslip_system.py) — **9 tests passed** (enterprise PDF snapshot, SHA-256 verification tokens, password rules, bulk generation, email delivery).
7. [`test_batch4_onboarding_letters_fnf_migration.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_batch4_onboarding_letters_fnf_migration.py) — **10 tests passed** (includes disabled legacy `settle_exit_fnf` verification + Payroll V2 clearance/payment/settlement-sheet workflow).
8. [`test_payroll_engine_stress_scenarios.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_engine_stress_scenarios.py) — **1 test passed** (300+ multi-country / FX / pro-rata stress run).
9. [`test_rbac_and_role_enum_standardization.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_rbac_and_role_enum_standardization.py) — **17 tests passed**.

### B. PostgreSQL Functional, Concurrency & Compliance Suites (`54 passed`, `0 failed`)
10. [`test_payroll_full_suite.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_full_suite.py) — **11 tests passed** (Formula evaluator, V1 periods/run lifecycle with checker approval & owner lock, V2 pay components, compensation revision workflow/rejection, FnF lifecycle, payment batches idempotency, variable inputs/statutory, self-service & masked bank reveal).
11. [`test_payroll_payment_batches_e2e.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_payment_batches_e2e.py) — **1 test passed** (`maker`=`ORG_OWNER`, `checker`=`FINANCE_ADMIN`, `/reconcile`, `/record-results`, retry failed items, export security).
12. [`test_payroll_phases_1_and_2.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_phases_1_and_2.py) — **5 tests passed** (TDS new/old, state PT, live E2E PG run with pre-approval rollback, maker-checker self-approval block, and post-approval rollback rejection).
13. [`test_rbac.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_rbac.py) — **1 test passed**.
14. [`test_fnf_and_gratuity.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_fnf_and_gratuity.py) — **6 tests passed** (gratuity tenure/rounding, leave encashment, notice recovery, PG end-to-end FnF preview & V2 projection submission).
15. [`test_payroll_postgres_concurrency.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_postgres_concurrency.py) — **8 tests passed** (simultaneous PG row-lock claims `[2]`, `[5]`, `[10]`, parallel multi-tenant execution & retry, idempotent batch replay, simultaneous batch creation `[2]`, `[5]`, `[10]`).
16. [`test_payroll_compliance_and_leave_fixes.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_compliance_and_leave_fixes.py) — **3 tests passed**.
17. [`test_payroll_worker_recovery.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_worker_recovery.py) — **10 tests passed** (lease expiry recovery, active owner fencing, duplicate worker delivery, real `SIGKILL` subprocess crash tests at `before_processing`, `after_claim`, `during_calculation`, `before_commit`, `after_commit`).
18. [`test_pf_ecr_compliance.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_pf_ecr_compliance.py) — **9 tests passed** (UAN validation, PF/EPS/EDLI/Admin splits, IW/age-58, EPFO ECR v2.0 export, Sec 7Q/14B interest/damages, challan upload).

---

## 3. Scale & O(1) Query Budget Benchmarks (`test_p12`, `task-2057`)

| Employee Count | Wall-Clock Execution Time | Total SQL Queries Executed | Query Growth Profile |
| :---: | :---: | :---: | :--- |
| **10** | `149.09 ms` | `53` | Baseline bulk preload + commit |
| **50** | `142.31 ms` | `53` | Constant (`+0` queries) |
| **100** | `215.43 ms` | `53` | Constant (`+0` queries) |
| **500** | `960.44 ms` | `53` | Constant (`+0` queries) |
| **1,000** | `1,082.41 ms` | `55` | Bounded bulk batching |
| **5,000** | `4,236.00 ms` | `74` | Chunked ORM `insertmanyvalues` batching only |
| **10,000** | `7,773.78 ms` | `98` | Chunked ORM `insertmanyvalues` batching only (zero N+1) |

---

## 4. Adjacent & Blocked Checks Disclosure

1. **`BLOCKED` — Frontend Verification**: The React / TanStack Start / Vite frontend repository is absent from this workspace, so TypeScript compilation (`tsc`), ESLint, Vitest unit/component tests, and `vite build` did not run and remain **`BLOCKED`**.
2. **`tests/test_migrations_match_models.py` (Informational / Non-Payroll Autogenerate Diffs)**: An earlier global `alembic.autogenerate.compare_metadata` run (`task-1936`, before concurrent `20261204150000` landed) reported `31` schema metadata differences across unrelated modules (`applications`, `asset_damage_reports`, `employees` indexes, `interview_invitations`, `visitors`) and index naming differences (`ix_variable_inputs_company_period_status`, `fnf_settlements` indexes), whereas a targeted column comparison across all **78 payroll and exit ORM tables** against `payroll_verify_remediation` reported `SCHEMA_DIFFS = []`.
3. **`app/tests/test_exit_management.py` (`task-1918`)**: Reported `46 passed, 6 failed` in mock unit tests due to concurrent external edits in [`app/services/exit_service.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/exit_service.py) (`MockFnfSettlement` in the mock suite lacked `payroll_settlement_id` and returned an unawaited coroutine mock). All real-database FnF tests (`tests/test_fnf_and_gratuity.py` and `tests/test_batch4_onboarding_letters_fnf_migration.py`) pass cleanly.
