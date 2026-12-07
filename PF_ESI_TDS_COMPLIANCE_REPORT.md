# PF, EPS, EDLI, ESI & TDS Statutory Compliance Report

## Status: PASS (Phase 1 Closeout Rules & Guardrails Verified Post-Edit)

This report covers **Tasks 06–10** implemented in [pf_eligibility_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/pf_eligibility_service.py), [statutory_pf_profiles.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/models/statutory_pf_profiles.py), and [statutory_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/statutory_service.py).

## 1. PF Form 11, Membership History & International Workers (Tasks 06–07)

- **Form 11 & Persistence (`EmployeeForm11Declaration`)**:
  - Schema enforces non-nullable `company_id`, previous EPF/EPS membership flags, `previous_uan`, `scheme_certificate_no`, `ppo_number`, `joining_wages_paise`, `is_first_time_employment`, `excluded_employee_status`, `verification_status`, and reviewer timestamps.
  - Missing mandatory Form 11 evidence flags blocking compliance codes (`require_form11_validation=True`) instead of inferring eligibility from current monthly basic wages alone.
- **International Workers (`EmployeeInternationalWorkerProfile` / `evaluate_international_worker_pf`)**:
  - Enforces Para 83 uncapped EPF wage applicability (domestic `₹15,000` / historical ceiling does not apply unless exempt under an active Social Security Agreement Certificate of Coverage).
  - Validates `ssa_country_code` against `INDIA_SSA_COUNTRIES`, `coc_number`, `coc_valid_from`/`coc_valid_to` against `period_start`, and `legal_review_status == "APPROVED"` (`EXEMPT_EPF_AND_EPS` vs `EXEMPT_EPS_ONLY`).
  - Records operative judicial posture notice (`Delhi HC DB SpiceJet & LG Electronics v. UOI, 2025-11-04` vs conflicting `Karnataka HC Stone Hill` ruling) requiring tenant legal review (`require_iw_clearance=True`).

## 2. Higher-Wage EPF & Higher-Pension EPS Authorizations (Task 08)

- **Multi-Party Approval (`PfHigherWageAuthorization` / `evaluate_higher_pension_authorizations`)**:
  - Independently tracks `EPF_ONLY`, `EPS_JOINT_OPTION`, and `EPF_AND_EPS` authorizations.
  - Requires `employee_consent_ref`, `employer_auth_ref`, and for higher EPS requires `epfo_approval_status == "EPFO_APPROVED"` with `epfo_joint_option_ref`; checkbox selection alone never unlocks higher pension.
  - Supports `additional_eps_1_16_pct_applicable`, effective date windows (`effective_from`/`effective_to`), `REJECTED`/`EXPIRED`/`REVOKED` states, and duplicate prevention (`409 Conflict` in `POST /api/v2/payroll/statutory/higher-pension/{employee_id}`).

## 3. Complex ESI Calculations & Contribution-Period Continuity (Task 09)

- **Wage-Basis Evaluation (`StatutoryService.calculate_esi`)**:
  - Supports `MONTHLY_TIME_RATED` (entitlement `/ 26`), `DAILY_RATED` (`daily_rate_paise` or `earned / worked_days`), and `PIECE_RATED` (`piece_rate_wages_paise / worked_days`) for daily wage exemption checks (`<= ₹176/day` from `2019-09-06`, `<= ₹137/day` from `2016-06-14`).
  - When `wage_basis` or `worked_days` / full time-rate wages are ambiguous and `raise_on_missing_wage_basis=True`, fails closed (`ValueError` / blocking exception) instead of guessing employee exemption.
- **Ceiling, Contribution Period & Statutory Rounding**:
  - Evaluates `covered_at_period_start` across Apr–Sep and Oct–Mar half-year contribution periods (`esi_contribution_period`): employees crossing `₹21,000` mid-contribution-period remain covered for the remainder of that contribution period while employer contribution continues even when employee share is exempt.
  - Uses `round_up_to_rupee_paise` (next higher whole rupee) per ESI (Central) Rules, 1950 Rule 51 (substituted G.S.R. 316, eff. `2004-10-01`) and Social Security (Central) Rules, 2026 Rule 19 (eff. `2026-05-08`).

## 4. Income-Tax TDS Across Financial Years & Regimes (Task 10)

- **Legislation & FY Rules (`StatutoryService._default_tax_rule` & `calculate_tds`)**:
  - **`OLD` Regime**: Standard deduction `₹50,000`; slabs `0%` (`<=2.5L`), `5%` (`2.5L–5L`), `20%` (`5L–10L`), `30%` (`>10L`); Chapter VI-A (`80C` ₹1.5L, `80D`, `80CCD(1B)` ₹50k, `80G`, `80TTA`, `80TTB`, `24(b)` ₹2L), HRA (`calculate_hra_exemption` + landlord PAN guard), LTA, PT (`<= ₹2,500`), employer NPS `80CCD(2)` (`10%` non-govt / `14%` govt); Sec 87A limit `₹5,00,000` (`max ₹12,500`).
  - **`NEW` Regime (FY-versioned)**:
    - `FY 2023-24`: std ded `₹50,000`; slabs up to `₹15L`; Sec 87A limit `₹7,00,000` (`max ₹25,000`) + marginal relief.
    - `FY 2024-25`: std ded `₹75,000`; revised 5%/10% slab widths (`3L–7L`, `7L–10L`); `80CCD(2)` raised to `14%` for non-govt employers; Sec 87A limit `₹7,00,000` + marginal relief.
    - `FY 2025-26` & `Tax Year 2026-27+ (ITA 2025)`: std ded `₹75,000`; slabs `0%` (`<=4L`), `5%` (`4L–8L`), `10%` (`8L–12L`), `15%` (`12L–16L`), `20%` (`16L–20L`), `25%` (`20L–24L`), `30%` (`>24L`); Sec 87A limit `₹12,00,000` (`max ₹60,000`) + marginal relief.
  - **Residency, Surcharge, Cess, One-Time Pay & Exit Settlement**:
    - `NON_RESIDENT` employees are excluded from Sec 87A rebate and Section 87A marginal relief.
    - Enforces slab-threshold surcharge + surcharge marginal relief + `4%` Health & Education Cess (`0.04`).
    - Incorporates verified vs declared investment proof cutoffs, previous-employer income & TDS, YTD TDS, one-time bonus marginal allocation, and `is_exit_month` final-month tax true-up (`rem = 1`).

## 5. Reproducible Verification Evidence

Verified post-final-edit in Batch 1 (command exited `0`, **`386 passed`**), including:
- `tests/test_statutory_pf_eps_esi_tds_closeout.py`
- `tests/test_statutory_phase1_tasks_05_to_10.py`
- `tests/test_statutory_pf_esi_pt_lwf_tds_form138_130.py`
- `tests/test_legacy_writer_hardening.py` (verifies `Jan–Mar` FY attribution and Form 11/IW/HP fail-closed enforcement in legacy sync path)
