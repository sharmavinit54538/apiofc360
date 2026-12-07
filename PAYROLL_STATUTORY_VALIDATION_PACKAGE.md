# OFC360 Payroll All-India Statutory Compliance Validation Package (Task 06)

- **Repository**: `C:\Users\Dell\OneDrive\Desktop\ofcb\apiofc360` (branch `dev`)
- **Primary Jurisdiction**: India (All 28 States + 8 Union Territories)
- **Software Implementation Status**: **`COMPLETE`** (deterministic integer-paise engines, fail-closed missing-context guards, effective-dated rate history, draft returns, Form 11 / IW / Higher Pension workflows)
- **Independent External CA / Legal Certification Status**: **`PENDING_EXTERNAL_APPROVAL` (`NO-GO`)** — Software regression checks do not substitute for independent legal/CA sign-off (`PAYROLL_CA_SIGNOFF_STATUS.md`).

---

## 1. Central Social Security & Direct Tax Statutory Anchor Sources

| Statute / Rule | Operative Code Behavior | Verified Primary Source / Reference | CA Review Priority |
| :--- | :--- | :--- | :---: |
| **EPF & MP Act / EPF Scheme, 2026** | Mandatory PF wage ceiling **₹15,000** through `2026-09-16`, revised to **₹25,000** effective **`2026-09-17`**; `12%` EE / `8.33%` EPS (age `< 58`) / remainder EPF + EDLI `0.5%` + Admin `0.5%`; nearest-rupee rounding; International Worker uncapped (`COEC/SSA` exempt); Form 11 & Higher Pension joint-option workflows ([`statutory_service.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/statutory_service.py)) | Ministry of Labour Gazette [**S.O. 5109(E)**](https://www.labour.gov.in/static/uploads/2026/09/2b0f1dbbd3769fc388416186ec145328.pdf) (17 Sep 2026, superseding S.O. 2702(E)); [**EPF Scheme, 2026**](https://pdunass.epfo.gov.in/wp-content/uploads/pdunass-documents/research/e-resources/labour-codes/schemes-2026/epf-scheme-2026.pdf) Paras 9(4), 18(3), 18(5) | **P0** (confirm transitional & paragraph 9(4) employee written option workflows) |
| **ESI Act, 1948** | Monthly gross ceiling **₹21,000** (**₹25,000** PwD); `0.75%` EE / `3.25%` ER rounded up to next rupee (`round_up_to_rupee_paise`); Apr–Sep & Oct–Mar contribution period lock-in via `get_esi_coverage_at_period_start()` | ESIC Contribution Periods & Wage Ceiling Notifications | **P1** |
| **Income Tax Act & Rules (TDS)** | Old vs New Regime slabs, ₹75k (New) / ₹50k (Old) standard deduction, Sec 87A rebate + marginal relief, surcharge slabs, 4% Health & Education Cess; Quarterly **`Form 24Q`** (`<= FY 2025-26`) vs **`Form 138`** (`>= FY 2026-27`); Annual **`Form 16`** vs **`Form 130`** (`generate_form138_draft`, `/statutory/returns/tds-quarterly`, `/statutory/form-130/generate`) | Income Tax Act 1961 / Income-tax Bill 2025 / Tax Year 2026-27 rules | **P0** (verify Finance Act slab boundaries & Form 138/130 schema fields) |
| **Payment of Gratuity Act & 4 Labour Codes** | `(15 / 26) * Last Drawn Wages * Completed Years` (`>6 months` rounded up); fixed-term pro-rata gratuity support; `50%` Code-on-Wages Basic+DA floor option (`labour_code_enabled` + `min_basic_wage_ratio`); explicit Finance gratuity authorization gate (`fnf_gratuity_authorizations`) | Code on Social Security, 2020 Sec 2(89) & Sec 53; Payment of Gratuity Act, 1972 | **P1** (confirm employer commencement / rule notification effective date) |

---

## 2. All-India Labour Welfare Fund (LWF) Matrix — All 36 Jurisdictions ([`lwf_catalog.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/lwf_catalog.py))

All monetary figures in `LWF_CATALOG` use integer paise and preserve historical effective dates. Verified establishment headcount loading fix: `StatutoryService.get_lwf_summary()` loads real `Branch` records via `Employee.branch_id` so establishment thresholds (`>=5`, `>=10`, `>=20`, `>=25`, `>=50`) and employer minimum floors execute accurately across multi-branch runs.

| State / UT Code | Jurisdiction | Applicable? | Current Rate (`EE / ER` INR) & Historical Dates | Frequency & Months | Threshold / Supervisory Limit / Fail-Closed Guard | Return Form & Due Rule |
| :---: | :--- | :---: | :--- | :--- | :--- | :--- |
| `AP` | Andhra Pradesh | Yes | `₹30 / ₹70` (`2000-01-01`) | `ANNUAL` `(12)` | `>=20` employees | Form D; Jan 31 |
| `AS` | Assam | Tea only | `COMMERCIAL` / `SHOPS_COMMERCIAL` = `₹0 / ₹0` | `NONE` `()` | **Fail-closed** if `establishment_type` missing (`requires_establishment_category=True`) | Tea Act 1959 review |
| `CG` | Chhattisgarh | Yes | `₹15 / ₹45` (`2000-01-01`) | `SEMI_ANNUAL` `(6, 12)` | `>=10`; Supervisory `>₹10,000` | Form A; Jul 15 / Jan 15 |
| `GA` | Goa | Yes | `₹60 / ₹180` (`2015-01-01`), hist `₹12 / ₹36` (`2000-01-01`) | `SEMI_ANNUAL` `(6, 12)` | `>=25`; Supervisory `>₹1,600` | Form A; Jul 31 / Jan 31 |
| `GJ` | Gujarat | Yes | `<=₹3k: ₹6/₹12`, `>₹3k: ₹12/₹24` (`2000-01-01`) | `SEMI_ANNUAL` `(6, 12)` | `>=10`; Supervisory `>₹3,500` | Form A; Jul 15 / Jan 15 |
| `HR` | Haryana | Yes | `0.2%` wages capped at **`₹35 / ₹70`** (`2026-01-01`), `₹34/₹68` (`2025`), `₹31/₹62` (`2024`), `₹25/₹50` (`2000`) | `MONTHLY` `(1..12)` | `>=10`; `HLWB/REV/2026/3436` | HLWB Return; Mar 31 |
| `KA` | Karnataka | Yes | **`₹50 / ₹100`** (`2025-01-10`, Act 05/2025), hist `₹20 / ₹40` (`2000-01-01`) | `ANNUAL` `(12)` | `>=50` employees | Form D (KLWB); Jan 15 |
| `KL` | Kerala | Yes | `SHOPS_COMMERCIAL`: `₹50 / ₹50` (`MONTHLY`); `FACTORY`: `₹45 / ₹45` (`2021-01-01`), hist `₹20 / ₹20` (`SEMI_ANNUAL 6, 12`) | Category-dependent | **Fail-closed** if `establishment_type` missing | Kerala LWB / Shops Fund |
| `MP` | Madhya Pradesh | Yes | `₹10 / ₹50` (`2025-01-01`) with **₹2,500 employer establishment floor**; hist `₹10 / ₹30` (`2000`) | `SEMI_ANNUAL` `(6, 12)` | `>=10`; Supervisory `>₹10,000` | MP LWB Return; Jul 15 / Jan 15 |
| `MH` | Maharashtra | Yes | **`₹25 / ₹75`** (`2024-03-18`, Mah. Act XXV of 2024); hist `<=3k ₹6/₹18`, `>3k ₹12/₹36` (`2000`) | `SEMI_ANNUAL` `(6, 12)` | `>=5`; Supervisory `>₹3,500` | Form A-1 (MLWB); Jul 15 / Jan 15 |
| `OD` | Odisha | Yes | `₹10 / ₹20` (`2015-01-01`, Rule 6(1)) | `SEMI_ANNUAL` `(6, 12)` | `>=20`; **Fail-closed** if `establishment_employee_count` missing | Odisha Statement; Jul 15 / Jan 15 |
| `PB` | Punjab | Yes | `₹5 / ₹20` (`2000-01-01`, Sec 9A); `₹10 / ₹40` 2025 bill pending final gazette commencement | `MONTHLY` `(1..12)` | `>=10`; check CA notification monitor | Punjab LWB; Apr 15 / Oct 15 |
| `TN` | Tamil Nadu | Yes | `₹20 / ₹40` (`2000-01-01`, Rule 11-A) | `ANNUAL` `(12)` | `>=5`; `supervisory_wage_limit=₹15,000` | Form A (TNLWB); Jan 31 |
| `TS` | Telangana | Yes | `₹2 / ₹5` (`2000-01-01`, Sec 8) | `ANNUAL` `(12)` | `>=20`; Supervisory `>₹1,600` | Form D; Jan 31 |
| `WB` | West Bengal | Yes | `₹3 / ₹30` (`2024-01-01`), hist `₹3 / ₹15` (`2000`) | `SEMI_ANNUAL` `(6, 12)` | `>=10`; Supervisory `>₹1,600` | WB LWB Return; Jul 15 / Jan 15 |
| `CH` | Chandigarh | Yes | `₹5 / ₹20` (`2000-01-01`) | `MONTHLY` `(1..12)` | `>=10` | Chandigarh LWB; Apr 15 / Oct 15 |
| `DH` | DNH & DD | Conditional | `DNH`: `₹0 / ₹0`; `DD`: `₹60 / ₹180` (`SEMI_ANNUAL 6, 12`) | Territory-dependent | **Fail-closed** if `sub_territory` missing | Goa/DD LWF Rules |
| `DL` | Delhi | Yes | `₹0.75 / ₹2.25` (`2000-01-01`) | `SEMI_ANNUAL` `(6, 12)` | `>=5`; Supervisory `>₹2,500` | Form A (DLWB); Jul 15 / Jan 15 |
| **`AR, BR, HP, JH, JK, LA, MN, ML, MZ, NL, RJ, SK, TR, UP, UK, AN, LD, PY`** (`18`) | Non-LWF States & UTs | No (`₹0 / ₹0`) | Explicit non-applicable entry (`is_applicable=False`) | `NONE` `()` | Never silently ignored or misclassified as unknown error | N/A |

- Unknown jurisdiction fallback guarantees **fail-closed `ValueError`** (never returns silent zero).

---

## 3. All-India Professional Tax (PT) & Tamil Nadu / MP Integrations ([`pt_catalog.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/pt_catalog.py))

1. **Monthly Slab States (`AP, AS, GJ, KA, MH, MZ, NL, SK, TR, TS, WB`)**:
   - Complete progressive salary slabs stored as integer paise, handling Maharashtra **February `₹300` equalization** & female `<= ₹25,000` exemption, Karnataka **Act 14/2023 & Act 33/2025 Feb `₹300`** / senior citizen age `>= 60` (`65` in AP/AS/GJ/MH/TS/JH/WB), Assam 2025 exemption threshold update, West Bengal Gazette `1607-F.T. 2026`, PwD `>= 40%` exemption, Armed Forces exemption, previous-employer PT credit, and **Constitutional Article 276(2) `₹2,500` annual cap** (`CONSTITUTIONAL_PT_ANNUAL_CAP_PAISE = 250_000`).
2. **Annual Assessment States (`MP, BR, JH, ML, MN, PB`)**:
   - **Madhya Pradesh (Task 04)**: Annualized salary assessment (`<=₹2.25L: ₹0`; `₹2.25L–₹3L: ₹125×12=₹1,500`; `₹3L–₹4L: ₹166×11+₹174=₹2,000`; `>₹4L: ₹208×11+₹212=₹2,500`) with March & exit-month YTD reconciliation; fail-closed `ValueError` if `annual_salary_paise` absent.
   - **Punjab (`PB`)**: Punjab State Development Tax Act 2018 (`₹200/month` strictly when `annual_salary_paise` exceeds basic IT exemption limit — ₹3L/₹4L New or ₹2.5L Old).
3. **Half-Yearly Assessment Jurisdictions (`TN, KL, PY`)**:
   - **Tamil Nadu Municipality Integration (Task 03)**: Extended `TN_MUNICIPALITIES` via `_tn_corp()` across **all 25 verified Tamil Nadu Municipal Corporations** (per Tamil Nadu Urban Local Bodies Rules, 2023 Rule 277 & Act 1998 Sec 117-C):
     `GCC` (Greater Chennai), `COIMBATORE`, `MADURAI`, `TRICHY`, `SALEM`, `TIRUNELVELI`, `VELLORE`, `THOOTHUKUDI`, `TIRUPPUR`, `ERODE`, `DINDIGUL`, `THANJAVUR`, `HOSUR`, `NAGERCOIL`, `AVADI`, `TAMBARAM`, `SIVAKASI`, `KARUR`, `KANCHEEPURAM`, `CUDDALORE`, `KUMBAKONAM`, `TIRUVANNAMALAI`, `PUDUKKOTTAI`, `NAMAKKAL`, `KARAIKUDI`.
   - Applies pre-`2024-10-01` legacy slabs vs `>= 2024-10-01` revised ULB slabs (`₹0 / ₹180 / ₹425 / ₹930 / ₹1,025 / ₹1,250` half-yearly) across `H1 (Apr–Sep, Aug deduction)` and `H2 (Oct–Mar, Jan deduction)`, supports mid-half-year increment true-ups (`Sep / Feb / Mar`), exit-month settlement, prior-employer credit, and **remains strictly fail-closed (`ValueError`) for unreviewed town panchayats / rural municipalities**.
   - **Kerala (`KL`)** (`G.O. (Sadha) 1149/2024/LSGD` effective `2024-10-01`) & **Puducherry (`PY`)**: Half-yearly slab engines in `Aug/Feb` (`KL`) and `Jun/Dec` (`PY`).
4. **Explicit Repealed / Exempt / Non-PT Jurisdictions (`AR, CG [exempt notification 2011-04-01], GA, HR, HP, OD [repealed eff. 2026-04-01], RJ, UP, UK, AN, CH, DH, DL, JK, LA, LD`)**: Explicit `₹0` metadata without false missing-rule errors.
