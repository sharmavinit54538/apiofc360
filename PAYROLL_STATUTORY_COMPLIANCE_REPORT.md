# OFC360 Payroll Statutory Compliance Verification

## Status: PARTIALLY VERIFIED (legal sign-off still required)

This report records targeted statutory source checks, not a legal compliance certification. The official 29 May 2026 Gazette notified ₹15,000 for Chapter III; the Ministry/PIB subsequently announced ₹25,000 effective 17 September 2026 and EPFO/PIB confirms a superseding Gazette notification exists. The Code defines “wage ceiling” as the amount for becoming a member under Chapters III and IV. These sources support the ceiling's effective date for mandatory membership. They do not, without reading the operative September Gazette and scheme provisions, settle whether the app's same ceiling is also correct as the contribution wage cap for every membership cohort. That is a production-critical open question because `calculate_pf` uses the ceiling to cap PF/EPS/EDLI contribution wages. PF contribution mechanics, transitional membership/EPS rules, ESI, state PT/LWF, TDS, gratuity, all return formats, and effective-date treatment across the full statutory engine remain independently unvalidated. [Official May 2026 Gazette: S.O. 2702(E)](https://www.labour.gov.in/static/uploads/2026/06/1dbfa6f5ef9510c30fa6c32008d1f816.pdf) [PIB Cabinet release](https://www.pib.gov.in/PressReleasePage.aspx?PRID=2310973&lang=1&reg=3) [PIB/EPFO release linking superseding Gazette copy](https://www.pib.gov.in/PressReleasePage.aspx?PRID=2313790&lang=2&reg=48) [Code on Social Security, 2020, section 2(89)](https://www.indiacode.nic.in/bitstream/123456789/16823/1/a2020-36.pdf)

### Finding STAT-01 — Effective-dated PF ceiling source

- **Root cause:** The code comment cites S.O. 5109(E), but an initial search surfaced a 2024 Gazette item with the same notification number, causing uncertainty about whether the 2026 ceiling/date were authentic.
- **Modified files:** None; the existing September 17, 2026 effective-date logic remains unchanged.
- **Evidence:** The Ministry's 16 September PIB release confirms the ₹25,000 ceiling effective 17 September 2026. A 23 September PIB/EPFO release confirms the Gazette notification exists and links to its copy. EPFO's official employer portal also references FAQs for the revision from ₹15,000 to ₹25,000.
- **Remaining risks:** The direct Gazette copy is hosted as a linked document; it should be retained alongside a statutory review record before financial production approval. Eligibility and contribution rules beyond the ceiling are not settled by these releases.
- **Status:** PARTIALLY FIXED (ceiling and effective date substantiated; full legal interpretation not certified).

### Finding STAT-02 — Independent legal verification across all statutory calculations

- **Root cause:** Prior test runs exercise configured PF/ESI/PT/LWF/TDS behavior but do not establish that every rule, wage definition, threshold, state rate, effective date, return format, or employee eligibility condition is legally current.
- **Modified files:** None for statutory formulas during this addendum.
- **Evidence:** `tests/test_pf_ecr_compliance.py` passed 9 tests within the 158-test focused PostgreSQL suite; payroll phases and compliance suites also passed within that suite. The 10,000-case benchmark explicitly says configured deductions are not legal certification.
- **Remaining risks:** Effective-date/rate verification, state-specific PT/LWF validation, ECR/export acceptance, and legal review remain outstanding.
- **Status:** NOT VERIFIED.

No unverified statutory rule was invented or changed. Treat any previous “verified” phrasing as software regression evidence only, not independent legal confirmation.
