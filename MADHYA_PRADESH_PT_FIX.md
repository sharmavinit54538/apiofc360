# Madhya Pradesh Annual Professional Tax Fix Report

## Status: PASS (Annual Salary Aggregation, Mid-Year Join/Exit, and Fail-Closed Run Integration Verified)

Implemented in [pt_catalog.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/pt_catalog.py), [run_statutory_context.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/run_statutory_context.py), [run_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/run_service.py), and [payroll_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll_service.py).

## 1. Governing Statute & Annual Slabs (`on_date >= 2018-04-01`)

Under Madhya Pradesh Vritti Kar Adhiniyam, 1995 (effective `2018-04-01`), liability is determined by **annual salary**, not isolated monthly gross:

| Annual Salary Slab (₹) | Annual Target (₹) | Regular Months (Apr–Feb) | March / Adjustment Month |
| :--- | :--- | :--- | :--- |
| `<= 2,25,000` | `₹0` | `₹0` | `₹0` |
| `2,25,001 – 3,00,000` | `₹1,500` | `₹125` | `₹125` |
| `3,00,001 – 4,00,000` | `₹2,000` | `₹166` | `₹174` (`11 * ₹166 + ₹174 = ₹2,000`) |
| `> 4,00,000` | `₹2,500` | `₹208` | `₹212` (`11 * ₹208 + ₹212 = ₹2,500`) |

## 2. Run-Service Integration & Fail-Closed Protection

- **Fail-Closed Safety Preserved**:
  - `evaluate_special_period_pt("MP", ...)` raises `ValueError("Madhya Pradesh PT requires verified annual_salary_paise; legacy monthly slab is unsafe.")` if `annual_salary_paise` is missing, non-int, or negative.
  - Historical dates `< 2018-04-01` raise `ValueError("Madhya Pradesh historical PT schedule requires review.")`.
- **Actual Payroll Run Execution Integration**:
  - `run_statutory_context.py` aggregates YTD posted `Payslip` gross earnings, prior PT deductions (`ytd_pt_paise`), previous-employer salary/PT (`previous_employer_pt_paise`), remaining active compensation months in the FY, mid-year revisions, and exit flags before invoking `StatutoryService.calculate_pt(...)` inside `PayrollRunService.execute_run_calculation` and legacy `PayrollService._process_pay_cycle`.
- **March & Exit-Month True-Up + Statutory Cap**:
  - When `month == 3` or `is_exit_month=True` (with YTD/previous-employer/exit context), balance delta is `max(0, min(annual_target, 250_000) - (ytd_pt_paise + previous_employer_pt_paise))`, strictly honoring the Article 276(2) `₹2,500` cap and preventing over-deduction on revisions or job switches.
- **Filing Pack**: `StatutoryReturnsService.generate_pt_state_return` exports MP lines under `Form 10 (MPCTD)` (due 10th of succeeding month).

## 3. Reproducible Verification Evidence

Verified post-final-edit in Batch 1 (`386 passed`), including `tests/test_statutory_pt_tn_mp_all_india.py::test_mp_annual_and_tn_municipality_run_service_end_to_end`.
