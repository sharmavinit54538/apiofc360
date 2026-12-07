# All-India Professional Tax (PT) Compliance Report

## Status: PASS (36 / 36 Jurisdictions Covered; Effective-Dated & Exempt-Aware)

This report documents All-India Professional Tax (PT) compliance across all **28 States and 8 Union Territories** in [pt_catalog.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/pt_catalog.py), [statutory_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/statutory_service.py), and [run_statutory_context.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/run_statutory_context.py).

## 1. Cross-State Controls & Statutory Exemptions

- **Constitutional Article 276(2) FY Ceiling**: Enforces `CONSTITUTIONAL_PT_ANNUAL_CAP_PAISE = 250_000` (`₹2,500`/FY), accounting for `ytd_pt_paise`, `previous_employer_pt_paise`, March balance reconciliation, and mid-year location transfers.
- **Exemptions**:
  - **Gender-based**: Maharashtra women salary threshold (`female <= ₹25,000/month => ₹0`).
  - **Age-based**: `compute_age_years` & `check_pt_exemption` enforce `senior_exempt_age` (`60`: `KA`, `PB`; `65`: `AP`, `AS`, `GJ`, `JH`, `MH`, `TS`, `WB`).
  - **Disability (`>=40%` PwD)**: `PWD_DISABILITY_EXEMPT` when `is_pwd=True` and `disability_percent is None or >= 40`.
  - **Armed Forces**: `ARMED_FORCES_EXEMPT` where `is_armed_forces_exempt=True`.
- **Special Month & Multi-Period Schedules**: Supports February ₹300 (`MH`), March/February annual balance adjustments (`KA`, `WB`, `MP`, `BR`, `JH`, `ML`, `MN`), half-yearly deduction cycles (`TN`: Aug/Jan; `KL`: Aug/Feb; `PY`: Jun/Dec), and historical repeal (`OD` repealed eff. `2026-04-01`).
- **Work-Location Transfers**: `run_statutory_context.py` resolves active branch/entity transfer dates within the payroll period so mid-period relocations select the applicable state and municipality context.

## 2. All-India Jurisdiction Registry (`36 / 36`)

### Active Salaried PT Jurisdictions

| Code | State / UT | Basis | Deduction Months | Senior Exemption | Return Form & Payment Due Rule |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `AP` | Andhra Pradesh | `MONTHLY` | 1–12 | 65 | Form V (APCTD) — 10th of succeeding month (`0` up to `₹15k`, `₹150` to `₹20k`, `₹200` `>₹20k`) |
| `AS` | Assam | `MONTHLY` | 1–12 | 65 | Form III (Assam PT) — End of succeeding month (Gazette 139/2025 aware) |
| `BR` | Bihar | `ANNUAL` | 1–12 (Mar bal) | — | Bihar PT Form III — 15th of succeeding month / Annual (`>₹3L`: `₹1k/₹2k/₹2.5k`) |
| `GJ` | Gujarat | `MONTHLY` | 1–12 | 65 | Form 5 (Gujarat PT) — 15th of succeeding month |
| `JH` | Jharkhand | `ANNUAL` | 1–12 (Mar bal) | 65 | Form JPT-03 (Quarterly) — 15th following quarter (`₹1.2k/₹1.8k/₹2.1k/₹2.5k`) |
| `KA` | Karnataka | `MONTHLY` | 1–12 | 60 | Form 5-A (Kar e-Prerana) — 20th of succeeding month (Acts 14/2023 & 33/2025 preserved) |
| `KL` | Kerala | `HALF_YEARLY` | 8, 2 | — | LSGD Half-Yearly PT Return — Aug 31 / Feb 28 (pre & post `2024-10-01` slabs) |
| `MP` | Madhya Pradesh | `ANNUAL` | 1–12 (Mar bal) | — | Form 10 (MPCTD) — 10th of succeeding month (see `MADHYA_PRADESH_PT_FIX.md`) |
| `MH` | Maharashtra | `MONTHLY` | 1–12 (Feb ₹300) | 65 | Form III-B (Mahagst) — End of month (female `<=₹25k` exempt; fail closed if gender missing) |
| `MN` | Manipur | `ANNUAL` | 1–12 (Mar bal) | — | Manipur PT Annual Return — Mar 30 |
| `ML` | Meghalaya | `ANNUAL` | 1–12 (Mar bal) | — | Meghalaya PT Return — Monthly / Annual assessment |
| `MZ` | Mizoram | `MONTHLY` | 1–12 | — | Mizoram PT Return — Monthly / Annual |
| `NL` | Nagaland | `MONTHLY` | 1–12 | — | Nagaland PT Return — Monthly |
| `PB` | Punjab | `ANNUAL` (`PSDT_THRESHOLD`) | 1–12 | 60 | PSDT-3 / Punjab Development Tax Return — ₹200/mo when annual salary `>` basic IT exemption |
| `SK` | Sikkim | `MONTHLY` | 1–12 | — | Sikkim PT Return — Monthly (`₹0`/`₹125`/`₹150`/`₹200`) |
| `TN` | Tamil Nadu | `HALF_YEARLY` | 8, 1 | — | Form 14 / Form 15 — Sep 30 / Mar 31 (ULB-wise; see `TAMIL_NADU_PT_COMPLIANCE.md`) |
| `TS` | Telangana | `MONTHLY` | 1–12 | 65 | Form V (TGCT) — 10th of succeeding month |
| `TR` | Tripura | `MONTHLY` | 1–12 | — | Tripura PT Return — Monthly |
| `WB` | West Bengal | `MONTHLY` | 1–12 | 65 | Form III (WBCTD) — 21st of succeeding month (Gazette 1607-F.T. 2026) |
| `PY` | Puducherry | `HALF_YEARLY` | 6, 12 | — | Puducherry Municipal Half-Yearly PT Return — Jun 30 / Dec 31 |

### Exempt / Non-PT Jurisdictions (`16` Jurisdictions)

- **`EXEMPT`**: `CG` (Notification `F-10/22/2011/CT/V(22)` eff. `2011-04-01`), `OD` (repealed eff. `2026-04-01`; historical dates before repeal remain supported).
- **`NONE` (`14` Jurisdictions)**: `AR`, `GA`, `HR`, `HP`, `RJ`, `UP`, `UK`, `AN`, `CH`, `DH`, `DL`, `JK`, `LA`, `LD`.

## 3. Reproducible Verification Evidence

Verified post-final-edit in Batch 1 (command exited `0`, **`386 passed`**), including:
- `tests/test_statutory_pt_state_closeout.py`
- `tests/test_statutory_pt_tn_mp_all_india.py`
- `tests/test_statutory_ka_effective_dates.py`
- `tests/test_legacy_writer_hardening.py` (verifies `evaluate_pt_and_lwf_with_context` & fail-closed MH gender guard)
