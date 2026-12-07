# All-India Labour Welfare Fund (LWF) Compliance Report

## Status: PASS (36 / 36 Jurisdictions Covered; Fail-Closed Guards Verified)

This report documents the implemented, verified All-India Labour Welfare Fund (LWF) engine covering all **28 Indian States and 8 Union Territories** in [lwf_catalog.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/lwf_catalog.py) and [statutory_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/statutory_service.py).

## 1. Architecture & Fail-Closed Protections

- **Explicit 36-Jurisdiction Registry**: `ALL_INDIA_JURISDICTION_CODES` explicitly enumerates all 28 states and 8 UTs (`AP`–`WB`, `AN`, `CH`, `DH`, `DL`, `JK`, `LA`, `LD`, `PY`). Unknown or unmapped state codes raise `ValueError` / fail closed via `resolve_lwf_version(...)` rather than assuming `₹0`.
- **Historical Version Resolution**: `resolve_lwf_version(code, on_date, ...)` resolves rate schedules effective on `on_date`, preventing future notifications from mutating historical payroll runs.
- **Karnataka LWF Preservation**: Preserves Karnataka Act 05/2025 (`effective_from=2025-01-10`: `₹50` employee / `₹100` employer in December, due Jan 15, Form D KLWB) vs historical Karnataka LWF Amendment Act 2017 (`effective_from=2000-01-01`: `₹20` employee / `₹40` employer).
- **Mandatory Establishment Context & Rounding**:
  - Haryana CPI revisions apply `0.2%` of wages rounded to rupee paise, capped at `₹35/₹70` (`2026-01-01`), `₹34/₹68` (`2025-01-01`), `₹31/₹62` (`2024-01-01`), and `₹25/₹50` historically.
  - Madhya Pradesh includes the statutory `₹2,500` establishment minimum employer contribution floor (`min_establishment_employer_paise=250_000`) alongside per-employee rates (`₹10` employee / `₹50` employer from `2025-01-01`; `₹10/₹30` prior).
  - Jurisdictions requiring explicit establishment metadata (`KL`: `SHOPS_COMMERCIAL` vs `FACTORY`; `AS`: commercial vs tea estates; `OD`: establishment employee count; `DH`: `DNH` vs `DD` sub-territory) fail closed until confirmed.
  - Exempt categories (`MANAGERIAL`, `ADMINISTRATIVE`, `SUPERVISORY` above statutory wage limits, `APPRENTICE`, `PART_TIME`) are evaluated per jurisdiction specification without overwriting tenant overrides or finalized historical runs.

## 2. State & Union Territory Schedule Summary

### Applicable LWF Jurisdictions

| Code | Jurisdiction | Frequency & Months | Current Effective Schedule (EE / ER) | Key Thresholds & Historical Notes | Payment / Return Due |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `AP` | Andhra Pradesh | Annual (12) | ₹30 / ₹70 | Establishment `>= 20` employees; Form D / AP LWB Annual Return | Jan 31 |
| `AS` | Assam | Conditional | `NONE` for `COMMERCIAL` / `SHOPS_COMMERCIAL` | General commercial excluded; requires confirmed establishment category | N/A (`COMMERCIAL`) |
| `CG` | Chhattisgarh | Semi-Annual (6, 12) | ₹15 / ₹45 | Est. `>= 10`; supervisory limit `₹10,000`; Form A (Shramev Jayate) | Jul 15 / Jan 15 |
| `GA` | Goa | Semi-Annual (6, 12) | ₹60 / ₹180 (`2015-01-01`); prior ₹12 / ₹36 | Est. `>= 25`; supervisory limit `₹1,600`; Form A | Jul 31 / Jan 31 |
| `GJ` | Gujarat | Semi-Annual (6, 12) | Slab `<=₹3,000`: ₹6/₹12; `>₹3,000`: ₹12/₹24 | Est. `>= 10`; supervisory limit `₹3,500`; Form A (GLWB Online) | Jul 15 / Jan 15 |
| `HR` | Haryana | Monthly (1–12) | `0.2%` capped ₹35 / ₹70 (`2026-01-01`) | Prior caps: ₹34/₹68 (`2025`), ₹31/₹62 (`2024`), ₹25/₹50 (`2000`); Est. `>= 10`; HLWB Annual Return | Mar 31 remittance |
| `KA` | Karnataka | Annual (12) | ₹50 / ₹100 (`2025-01-10`); prior ₹20 / ₹40 | Est. `>= 50` (Sec 2(4)); Form D (KLWB) | Jan 15 |
| `KL` | Kerala | Conditional | `SHOPS_COMMERCIAL`: ₹50/₹50 Monthly (1–12); `FACTORY`: ₹45/₹45 Semi-Annual (`2021`, prior ₹20/₹20) | Fails closed without confirmed establishment category; KSCWWF / Form A | 5th succeeding mo / Jul 15 & Jan 15 |
| `MP` | Madhya Pradesh | Semi-Annual (6, 12) | ₹10 / ₹50 (`2025-01-01`, `₹2,500` ER est. floor); prior ₹10 / ₹30 | Est. `>= 10`; supervisory limit `₹10,000` | Jul 15 / Jan 15 |
| `MH` | Maharashtra | Semi-Annual (6, 12) | Flat ₹25 / ₹75 (`2024-03-18`, Mah. Act XXV of 2024) | Pre-2024 (`<=₹3,000` ₹6/₹18; `>₹3,000` ₹12/₹36); Est. `>= 5`; supervisory `₹3,500`; Form A-1 | Jul 15 / Jan 15 (Return Jul 31 / Jan 31) |
| `OD` | Odisha | Semi-Annual (6, 12) | ₹10 / ₹20 (Rule 6(1) of 2015 Rules) | Requires `establishment_employee_count` (`>= 20` threshold) | Jul 15 / Jan 15 |
| `PB` | Punjab | Monthly (1–12) | ₹5 / ₹20 (Sec 9A; 2025 `₹10/₹40` amendment noted pending final gazette commencement) | Est. `>= 10`; Punjab LWB Form | Apr 15 / Oct 15 |
| `TN` | Tamil Nadu | Annual (12) | ₹20 / ₹40 (Rule 11-A) | Est. `>= 5`; supervisory limit `₹15,000`; Form A (TNLWB) | Jan 31 |
| `TS` | Telangana | Annual (12) | ₹2 / ₹5 (Sec 8) | Est. `>= 20`; supervisory limit `₹1,600`; Form D (Telangana LWB) | Jan 31 |
| `WB` | West Bengal | Semi-Annual (6, 12) | ₹3 / ₹30 (`2024-01-01`); prior ₹3 / ₹15 | Est. `>= 10`; supervisory limit `₹1,600`; WB LWB Half-Yearly Form | Jul 15 / Jan 15 |
| `CH` | Chandigarh | Monthly (1–12) | ₹5 / ₹20 | Est. `>= 10`; Chandigarh LWB Half-Yearly Return | Apr 15 / Oct 15 |
| `DH` | Dadra & Nagar Haveli and Daman & Diu | Conditional | `DNH`: ₹0/₹0 (`NONE`); `DD`: ₹60/₹180 Semi-Annual (6, 12) | Requires confirmed sub-territory (`DNH` vs `DD`); fails closed otherwise | Jul 15 / Jan 15 (`DD`) |
| `DL` | Delhi | Semi-Annual (6, 12) | ₹0.75 / ₹2.25 | Est. `>= 5`; supervisory limit `₹2,500`; Form A (DLWB) | Jul 15 / Jan 15 |

### Confirmed Non-Applicable Jurisdictions (`18` Jurisdictions)

Explicitly mapped via `_non_applicable(...)` returning `₹0 / ₹0` (`frequency="NONE"`):
`AR`, `BR`, `HP`, `JH`, `JK`, `LA`, `MN`, `ML`, `MZ`, `NL`, `RJ`, `SK`, `TR`, `UP`, `UK`, `AN`, `LD`, `PY`.

## 3. Reproducible Verification Evidence

Verified post-final-edit in Batch 1 (command exited `0`, **`386 passed` across all 17 unit/SQLite suites**), including:
- `tests/test_statutory_lwf_all_india.py`
- `tests/test_statutory_ka_effective_dates.py`
- `tests/test_statutory_pf_eps_esi_tds_closeout.py`
- `tests/test_legacy_writer_hardening.py` (verifies `employee_lwf` inclusion in legacy writer deductions)
