# Tamil Nadu Municipality-Wise Professional Tax Compliance Report

## Status: PASS (10 Municipal Corporations Implemented; Fail-Closed Guard Preserved)

Implemented in [pt_catalog.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/pt_catalog.py), [run_statutory_context.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/run_statutory_context.py), and [statutory_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/statutory_service.py).

## 1. Local-Body Resolution & Fail-Closed Protection

- **Supported ULBs (`TN_MUNICIPALITIES`, `10` corporations + alias mapping)**:
  `GCC` (Greater Chennai Corporation; aliases `CHENNAI`, `GCC`, `GREATER CHENNAI CORPORATION`, `MADRAS`), `COIMBATORE` (`CCMC`), `MADURAI`, `TRICHY` (`TIRUCHIRAPPALLI`), `SALEM`, `HOSUR`, `TIRUPPUR` (`TIRUPUR`), `ERODE`, `TAMBARAM`, and `AVADI`.
- **Fail-Closed Validation**:
  When an employee's statutory state resolves to `TN`, both `evaluate_tn_municipality_pt(...)` and `PayrollRunService` refuse to apply any generic monthly PT slab if either:
  1. `municipality` cannot be resolved to a reviewed Tamil Nadu ULB (`"Tamil Nadu PT requires reviewed municipality and half-yearly income rules; legacy monthly slab is unsafe."`), or
  2. `half_yearly_income_paise` is missing / non-integer (`"Tamil Nadu PT requires reviewed municipality and half-yearly income rules; half_yearly_income_paise is missing."`).

## 2. Historical & Revised Half-Yearly Slabs

Each corporation spec versions half-yearly slabs around **`revision_date = 2024-10-01`** under the TN Urban Local Bodies Act, 1998 & Rules, 2023 Rule 277:

| Half-Yearly Gross Salary (₹) | Legacy Slab (`< 2024-10-01`) | Revised Slab (`>= 2024-10-01`) |
| :--- | :--- | :--- |
| `<= 21,000` | `₹0` | `₹0` |
| `21,001 – 30,000` | `₹135` | `₹180` |
| `30,001 – 45,000` | `₹315` | `₹425` |
| `45,001 – 60,000` | `₹690` | `₹930` |
| `60,001 – 75,000` | `₹1,025` | `₹1,025` |
| `> 75,000` | `₹1,250` | `₹1,250` |

## 3. Assessment Windows, Transfers, Mid-Period Join/Exit & True-Ups

- **Half-Year Periods**:
  - **H1** (months `4–9`, Apr–Sep): primary assessment month **`8` (August)**; payment/return due **Sep 30**.
  - **H2** (months `10–3`, Oct–Mar): primary assessment month **`1` (January)**; payment/return due **Mar 31**.
- **Prior & Previous-Employer Credit**: Deducts `half_year_pt_paid_paise + previous_employer_half_year_pt_paise` from the assessed half-yearly slab (`net_half_year_balance = max(0, half_year_tax - paid_already)`).
- **Mid-Period Exit & Increment True-Ups**:
  - `is_exit_month=True` settles any remaining `net_half_year_balance` at exit.
  - Months `9`, `2`, `3` perform true-up deduction if a salary revision pushed aggregated half-yearly earnings into a higher slab after the Aug/Jan deduction.
- **Exemptions**: Senior/PwD/Armed-Forces exemptions (`check_pt_exemption`) override liability when applicable.
- **Returns**: Exports under `TN ULB Rule 277 Form 14` / `Form 14 / Form 15 (GCC PT)` via `StatutoryReturnsService.generate_pt_state_return`.

## 4. Verification Evidence

Verified post-final-edit in Batch 1 (`386 passed`), specifically `tests/test_statutory_pt_tn_mp_all_india.py` (including `test_mp_annual_and_tn_municipality_run_service_end_to_end`).
