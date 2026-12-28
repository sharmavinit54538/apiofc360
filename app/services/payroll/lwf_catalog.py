"""All-India Labour Welfare Fund (LWF) statutory catalog across 28 States and 8 UTs.

Every monetary figure is stored in integer paise. Historical effective-dated
versions are preserved so prior-period payroll calculations and audits never
silently apply newer statutory notifications retroactively.

Jurisdictions with dual or establishment-conditional statutes (KL, AS, OD, DH)
fail closed unless the caller or tenant statutory rule confirms the required
establishment context (category, employee count, or UT notification status).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from app.services.payroll.money import as_decimal, round_to_rupee_paise


ALL_INDIA_JURISDICTION_CODES: tuple[str, ...] = (
    # 28 States
    "AP", "AR", "AS", "BR", "CG", "GA", "GJ", "HR", "HP", "JH",
    "KA", "KL", "MP", "MH", "MN", "ML", "MZ", "NL", "OD", "PB",
    "RJ", "SK", "TN", "TS", "TR", "UP", "UK", "WB",
    # 8 Union Territories
    "AN", "CH", "DH", "DL", "JK", "LA", "LD", "PY",
)


LWF_STATE_ALIASES: dict[str, str] = {
    "ANDHRA PRADESH": "AP", "AP": "AP",
    "ARUNACHAL PRADESH": "AR", "AR": "AR",
    "ASSAM": "AS", "AS": "AS",
    "BIHAR": "BR", "BR": "BR",
    "CHHATTISGARH": "CG", "CG": "CG", "CT": "CG",
    "GOA": "GA", "GA": "GA",
    "GUJARAT": "GJ", "GJ": "GJ",
    "HARYANA": "HR", "HR": "HR",
    "HIMACHAL PRADESH": "HP", "HP": "HP",
    "JHARKHAND": "JH", "JH": "JH",
    "KARNATAKA": "KA", "KA": "KA",
    "KERALA": "KL", "KL": "KL",
    "MADHYA PRADESH": "MP", "MP": "MP",
    "MAHARASHTRA": "MH", "MH": "MH",
    "MANIPUR": "MN", "MN": "MN",
    "MEGHALAYA": "ML", "ML": "ML",
    "MIZORAM": "MZ", "MZ": "MZ",
    "NAGALAND": "NL", "NL": "NL",
    "ODISHA": "OD", "ORISSA": "OD", "OD": "OD", "OR": "OD",
    "PUNJAB": "PB", "PB": "PB",
    "RAJASTHAN": "RJ", "RJ": "RJ",
    "SIKKIM": "SK", "SK": "SK",
    "TAMIL NADU": "TN", "TAMILNADU": "TN", "TN": "TN",
    "TELANGANA": "TS", "TS": "TS", "TG": "TS",
    "TRIPURA": "TR", "TR": "TR",
    "UTTAR PRADESH": "UP", "UP": "UP",
    "UTTARAKHAND": "UK", "UTTARANCHAL": "UK", "UK": "UK", "UA": "UK", "UT": "UK",
    "WEST BENGAL": "WB", "WB": "WB",
    "ANDAMAN AND NICOBAR ISLANDS": "AN", "ANDAMAN AND NICOBAR": "AN", "AN": "AN",
    "CHANDIGARH": "CH", "CH": "CH",
    "DADRA AND NAGAR HAVELI AND DAMAN AND DIU": "DH",
    "DADRA AND NAGAR HAVELI": "DH", "DNH": "DH", "DN": "DH",
    "DAMAN AND DIU": "DH", "DD": "DH", "DH": "DH",
    "DELHI": "DL", "NCT OF DELHI": "DL", "NEW DELHI": "DL", "DL": "DL",
    "JAMMU AND KASHMIR": "JK", "JK": "JK",
    "LADAKH": "LA", "LA": "LA",
    "LAKSHADWEEP": "LD", "LD": "LD",
    "PUDUCHERRY": "PY", "PONDICHERRY": "PY", "PY": "PY",
    # Major cities
    "MUMBAI": "MH", "PUNE": "MH", "NAGPUR": "MH", "THANE": "MH",
    "BENGALURU": "KA", "BANGALORE": "KA", "MYSURU": "KA",
    "CHENNAI": "TN", "COIMBATORE": "TN", "MADURAI": "TN",
    "HYDERABAD": "TS", "VISAKHAPATNAM": "AP", "VIJAYAWADA": "AP",
    "GURUGRAM": "HR", "GURGAON": "HR", "FARIDABAD": "HR",
    "KURUKSHETRA": "HR", "PANIPAT": "HR", "KARNAL": "HR", "AMBALA": "HR",
    "ROHTAK": "HR", "HISAR": "HR", "SONIPAT": "HR", "PANCHKULA": "HR",
    "NOIDA": "UP", "LUCKNOW": "UP", "KANPUR": "UP",
    "KOLKATA": "WB", "AHMEDABAD": "GJ", "SURAT": "GJ", "VADODARA": "GJ",
    "JAIPUR": "RJ", "INDORE": "MP", "BHOPAL": "MP",
    "KOCHI": "KL", "THIRUVANANTHAPURAM": "KL", "BHUBANESWAR": "OD",
    "PATNA": "BR", "RANCHI": "JH", "RAIPUR": "CG", "GUWAHATI": "AS",
    "MOHALI": "PB", "LUDHIANA": "PB", "PANAJI": "GA",
}


@dataclass(frozen=True)
class LWFRateVersion:
    """Single effective-dated LWF contribution schedule."""

    effective_from: date
    employee_paise: int = 0
    employer_paise: int = 0
    frequency: str = "NONE"
    applicable_months: tuple[int, ...] = ()
    wage_slabs: tuple[dict[str, Any], ...] = ()
    employee_rate: Optional[str] = None
    employee_cap_paise: Optional[int] = None
    employer_multiplier: int = 2
    employer_cap_paise: Optional[int] = None
    min_establishment_employer_paise: int = 0
    establishment_threshold_employees: Optional[int] = None
    notification: str = ""
    payment_due_rule: str = ""
    return_form: str = ""
    return_due_rule: str = ""
    note: str = ""


_LEGACY_907A_LWF_SIGNATURES: frozenset[tuple[str, int, int, str, tuple[int, ...]]] = frozenset({
    ("TN", 0, 0, "ANNUAL", (12,)),
    ("TS", 0, 0, "ANNUAL", (12,)),
    ("WB", 0, 0, "HALF_YEARLY", (6, 12)),
    ("DL", 100, 300, "HALF_YEARLY", (6, 12)),
    ("GJ", 600, 1200, "HALF_YEARLY", (6, 12)),
    ("KA", 2000, 4000, "ANNUAL", (12,)),
    ("MH", 1200, 3600, "HALF_YEARLY", (6, 12)),
    ("HR", 2500, 5000, "MONTHLY", tuple(range(1, 13))),
    ("MP", 0, 0, "HALF_YEARLY", (6, 12)),
})


_EXEMPT_ESTABLISHMENT_TYPES: frozenset[str] = frozenset({
    "EXEMPT",
    "GOVERNMENT",
    "GOVT",
    "LOCAL_BODY",
    "CHARITABLE",
    "NON_PROFIT_EXEMPT",
    "EXEMPT_ESTABLISHMENT",
})


@dataclass(frozen=True)
class LWFJurisdictionSpec:
    """Statutory LWF metadata and effective-dated rate history for one jurisdiction."""

    state_code: str
    state_name: str
    is_applicable: bool
    governing_act: str
    establishment_threshold_employees: Optional[int] = None
    supervisory_wage_limit_paise: Optional[int] = None
    salary_eligibility_threshold_paise: Optional[int] = None
    exempt_categories: tuple[str, ...] = ("MANAGERIAL", "ADMINISTRATIVE", "APPRENTICE")
    requires_establishment_category: bool = False
    requires_establishment_count: bool = False
    requires_sub_territory_review: bool = False
    applicable_establishments: str = "Factories, Shops and Commercial Establishments"
    versions: tuple[LWFRateVersion, ...] = ()
    establishment_variants: Optional[dict[str, tuple[LWFRateVersion, ...]]] = None


def _non_applicable(code: str, name: str, note: str = "No Labour Welfare Fund Act enacted/enforced.") -> LWFJurisdictionSpec:
    return LWFJurisdictionSpec(
        state_code=code,
        state_name=name,
        is_applicable=False,
        governing_act=note,
        exempt_categories=(),
        applicable_establishments="Not applicable",
        versions=(
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=0,
                employer_paise=0,
                frequency="NONE",
                applicable_months=(),
                notification=note,
                payment_due_rule="N/A",
                return_form="N/A",
                return_due_rule="N/A",
            ),
        ),
    )


LWF_CATALOG: dict[str, LWFJurisdictionSpec] = {
    "AP": LWFJurisdictionSpec(
        state_code="AP",
        state_name="Andhra Pradesh",
        is_applicable=True,
        governing_act="Andhra Pradesh Labour Welfare Fund Act, 1987 & Rules, 1988",
        establishment_threshold_employees=20,
        supervisory_wage_limit_paise=None,
        exempt_categories=("MANAGERIAL", "SUPERVISORY", "APPRENTICE", "PART_TIME"),
        applicable_establishments="Factories, motor transport, shops & commercial establishments >= 20 employees",
        versions=(
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=3000,
                employer_paise=7000,
                frequency="ANNUAL",
                applicable_months=(12,),
                notification="AP LWF Act 1987 Sec 8 / Rules (₹30 employee, ₹70 employer)",
                payment_due_rule="On or before January 31 following December 31",
                return_form="Form D / AP LWB Annual Return",
                return_due_rule="January 31",
            ),
        ),
    ),
    "AS": LWFJurisdictionSpec(
        state_code="AS",
        state_name="Assam",
        is_applicable=True,
        governing_act="Assam Tea Plantations Employees Welfare Fund Act, 1959 (tea estates only; no general commercial LWF)",
        requires_establishment_category=True,
        exempt_categories=(),
        applicable_establishments="Tea plantations only; general shops/IT/commercial establishments are not covered",
        versions=(
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=0,
                employer_paise=0,
                frequency="NONE",
                applicable_months=(),
                notification="General commercial establishments excluded; tea estates subject to statutory review",
            ),
        ),
        establishment_variants={
            "COMMERCIAL": (
                LWFRateVersion(
                    effective_from=date(2000, 1, 1),
                    employee_paise=0,
                    employer_paise=0,
                    frequency="NONE",
                    applicable_months=(),
                    notification="Assam has no general commercial LWF statute (Assam Act XVI of 1959 covers tea plantations only)",
                    payment_due_rule="N/A",
                    return_form="N/A",
                    return_due_rule="N/A",
                ),
            ),
            "SHOPS_COMMERCIAL": (
                LWFRateVersion(
                    effective_from=date(2000, 1, 1),
                    employee_paise=0,
                    employer_paise=0,
                    frequency="NONE",
                    applicable_months=(),
                    notification="Assam has no general shops/commercial LWF statute",
                    payment_due_rule="N/A",
                    return_form="N/A",
                    return_due_rule="N/A",
                ),
            ),
        },
    ),
    "CG": LWFJurisdictionSpec(
        state_code="CG",
        state_name="Chhattisgarh",
        is_applicable=True,
        governing_act="Chhattisgarh Shram Kalyan Nidhi Adhiniyam, 1982",
        establishment_threshold_employees=10,
        supervisory_wage_limit_paise=1_000_000,  # Rs 10,000/month
        exempt_categories=("MANAGERIAL", "ADMINISTRATIVE", "APPRENTICE"),
        applicable_establishments="Factories, motor transport undertakings, shops & commercial establishments",
        versions=(
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=1500,
                employer_paise=4500,
                frequency="SEMI_ANNUAL",
                applicable_months=(6, 12),
                notification="CG Shram Kalyan Nidhi Adhiniyam 1982 (₹15 employee, ₹45 employer half-yearly)",
                payment_due_rule="July 15 (H1 Jun 30) and January 15 (H2 Dec 31)",
                return_form="Form A (Shramev Jayate)",
                return_due_rule="July 15 and January 15",
            ),
        ),
    ),
    "GA": LWFJurisdictionSpec(
        state_code="GA",
        state_name="Goa",
        is_applicable=True,
        governing_act="Goa, Daman and Diu Labour Welfare Fund Act, 1986 & Goa Rules, 1990 (Goa Act 9 of 2015)",
        establishment_threshold_employees=25,
        supervisory_wage_limit_paise=160_000,  # Rs 1,600/month
        exempt_categories=("MANAGERIAL", "ADMINISTRATIVE", "APPRENTICE"),
        applicable_establishments="Factories and establishments under Goa Shops & Establishments Act (>= 25 employees)",
        versions=(
            LWFRateVersion(
                effective_from=date(2015, 1, 1),
                employee_paise=6000,
                employer_paise=18000,
                frequency="SEMI_ANNUAL",
                applicable_months=(6, 12),
                notification="Goa LWF (Amendment) Act 2015 (₹60 employee, ₹180 employer half-yearly)",
                payment_due_rule="July 31 (H1) and January 31 (H2)",
                return_form="Form A / Goa LWB Return",
                return_due_rule="July 31 and January 31",
            ),
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=1200,
                employer_paise=3600,
                frequency="SEMI_ANNUAL",
                applicable_months=(6, 12),
                notification="Pre-2015 Goa LWF rates (₹12 employee, ₹36 employer)",
                payment_due_rule="July 31 (H1) and January 31 (H2)",
                return_form="Form A",
                return_due_rule="July 31 and January 31",
            ),
        ),
    ),
    "GJ": LWFJurisdictionSpec(
        state_code="GJ",
        state_name="Gujarat",
        is_applicable=True,
        governing_act="Bombay Labour Welfare Fund (Gujarat Extension & Amendment) Act, 1961",
        establishment_threshold_employees=10,
        supervisory_wage_limit_paise=350_000,  # Rs 3,500/month
        exempt_categories=("MANAGERIAL", "ADMINISTRATIVE", "APPRENTICE"),
        applicable_establishments="Factories and establishments >= 10 employees",
        versions=(
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=1200,
                employer_paise=2400,
                frequency="SEMI_ANNUAL",
                applicable_months=(6, 12),
                wage_slabs=(
                    {"min_gross_paise": 0, "max_gross_paise": 300_000, "employee_paise": 600, "employer_paise": 1200},
                    {"min_gross_paise": 300_001, "max_gross_paise": None, "employee_paise": 1200, "employer_paise": 2400},
                ),
                notification="Gujarat LWF Act/Rules (<=₹3,000: ₹6/₹12; >₹3,000: ₹12/₹24 half-yearly)",
                payment_due_rule="July 15 (Jun 30 rolls) and January 15 (Dec 31 rolls)",
                return_form="Form A (GLWB Online)",
                return_due_rule="July 15 and January 15",
            ),
        ),
    ),
    "HR": LWFJurisdictionSpec(
        state_code="HR",
        state_name="Haryana",
        is_applicable=True,
        governing_act="Punjab Labour Welfare Fund Act, 1965 (Haryana Amendment) Sec 9A",
        establishment_threshold_employees=10,
        exempt_categories=("APPRENTICE",),
        applicable_establishments="Factories and commercial establishments (>= 10 employees)",
        versions=(
            LWFRateVersion(
                effective_from=date(2026, 1, 1),
                employee_paise=3500,
                employer_paise=7000,
                frequency="MONTHLY",
                applicable_months=tuple(range(1, 13)),
                employee_rate="0.002",
                employee_cap_paise=3500,
                employer_multiplier=2,
                employer_cap_paise=7000,
                notification="HLWB/REV/2026/3436 (eff. 2026-01-01): 0.2% wages capped at ₹35/₹70",
                payment_due_rule="Monthly deduction; annual remittance by March 31",
                return_form="HLWB Annual Return",
                return_due_rule="March 31",
            ),
            LWFRateVersion(
                effective_from=date(2025, 1, 1),
                employee_paise=3400,
                employer_paise=6800,
                frequency="MONTHLY",
                applicable_months=tuple(range(1, 13)),
                employee_rate="0.002",
                employee_cap_paise=3400,
                employer_multiplier=2,
                employer_cap_paise=6800,
                notification="Haryana LWF CPI Revision 2025 (eff. 2025-01-01): ₹34/₹68 cap",
                payment_due_rule="March 31",
                return_form="HLWB Annual Return",
                return_due_rule="March 31",
            ),
            LWFRateVersion(
                effective_from=date(2024, 1, 1),
                employee_paise=3100,
                employer_paise=6200,
                frequency="MONTHLY",
                applicable_months=tuple(range(1, 13)),
                employee_rate="0.002",
                employee_cap_paise=3100,
                employer_multiplier=2,
                employer_cap_paise=6200,
                notification="Haryana LWF CPI Revision 2024 (eff. 2024-01-01): ₹31/₹62 cap",
                payment_due_rule="March 31",
                return_form="HLWB Annual Return",
                return_due_rule="March 31",
            ),
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=2500,
                employer_paise=5000,
                frequency="MONTHLY",
                applicable_months=tuple(range(1, 13)),
                employee_rate="0.002",
                employee_cap_paise=2500,
                employer_multiplier=2,
                employer_cap_paise=5000,
                notification="Haryana LWF historical cap (₹25/₹50)",
                payment_due_rule="March 31",
                return_form="HLWB Annual Return",
                return_due_rule="March 31",
            ),
        ),
    ),
    "KA": LWFJurisdictionSpec(
        state_code="KA",
        state_name="Karnataka",
        is_applicable=True,
        governing_act=(
            "Karnataka Labour Welfare Fund Act, 1965 & (Amendment) Acts, 2025 "
            "(Karnataka Act 05/2025 & Act 05/2026)"
        ),
        establishment_threshold_employees=50,
        exempt_categories=("MANAGERIAL", "ADMINISTRATIVE", "APPRENTICE"),
        applicable_establishments=(
            "Factories and shops/commercial establishments (>= 50 employees before 2026-01-07; "
            ">= 10 employees eff. 2026-01-07 under Karnataka Act 05/2026 Sec 2(4))"
        ),
        versions=(
            LWFRateVersion(
                effective_from=date(2026, 1, 7),
                employee_paise=5000,
                employer_paise=10000,
                frequency="ANNUAL",
                applicable_months=(12,),
                establishment_threshold_employees=10,
                notification=(
                    "Karnataka Labour Welfare Fund (Amendment) Act, 2025 (Karnataka Act No. 05 of 2026, "
                    "pub. 2026-01-07): Sec 2(4) threshold lowered from 50 to 10 or more employees; "
                    "₹50 employee / ₹100 employer annual Dec"
                ),
                payment_due_rule="On or before January 15 following December",
                return_form="Form D (KLWB)",
                return_due_rule="January 15",
            ),
            LWFRateVersion(
                effective_from=date(2025, 1, 10),
                employee_paise=5000,
                employer_paise=10000,
                frequency="ANNUAL",
                applicable_months=(12,),
                establishment_threshold_employees=50,
                notification="Karnataka Act 05/2025 Sec 7A(2) (eff. 2025-01-10): ₹50 employee / ₹100 employer annual Dec",
                payment_due_rule="On or before January 15 following December",
                return_form="Form D (KLWB)",
                return_due_rule="January 15",
            ),
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=2000,
                employer_paise=4000,
                frequency="ANNUAL",
                applicable_months=(12,),
                establishment_threshold_employees=50,
                notification="Karnataka LWF (Amendment) Act 2017: ₹20 employee / ₹40 employer annual Dec",
                payment_due_rule="January 15",
                return_form="Form D (KLWB)",
                return_due_rule="January 15",
            ),
        ),
    ),
    "KL": LWFJurisdictionSpec(
        state_code="KL",
        state_name="Kerala",
        is_applicable=True,
        governing_act="Kerala Shops & Commercial Establishments Workers Welfare Fund Act, 2006 OR Kerala LWF Act, 1975",
        requires_establishment_category=True,
        exempt_categories=("APPRENTICE",),
        applicable_establishments="Requires distinguishing SHOPS_COMMERCIAL (₹50/₹50 monthly) vs FACTORY/PLANTATION (₹45/₹45 half-yearly)",
        establishment_variants={
            "SHOPS_COMMERCIAL": (
                LWFRateVersion(
                    effective_from=date(2006, 1, 1),
                    employee_paise=5000,
                    employer_paise=5000,
                    frequency="MONTHLY",
                    applicable_months=tuple(range(1, 13)),
                    notification="Kerala Shops & Commercial Establishments Workers Welfare Fund Scheme: ₹50/₹50 monthly",
                    payment_due_rule="5th of the succeeding month",
                    return_form="KSCWWF Monthly Remittance Statement",
                    return_due_rule="5th of succeeding month",
                ),
            ),
            "FACTORY": (
                LWFRateVersion(
                    effective_from=date(2021, 1, 1),
                    employee_paise=4500,
                    employer_paise=4500,
                    frequency="SEMI_ANNUAL",
                    applicable_months=(6, 12),
                    notification="Kerala LWF (Amendment) Act, 2021: ₹45/₹45 half-yearly (factories/plantations)",
                    payment_due_rule="July 15 and January 15",
                    return_form="Form A (KLWF Board)",
                    return_due_rule="July 15 and January 15",
                ),
                LWFRateVersion(
                    effective_from=date(2000, 1, 1),
                    employee_paise=2000,
                    employer_paise=2000,
                    frequency="SEMI_ANNUAL",
                    applicable_months=(6, 12),
                    notification="Historical Kerala LWF Act 1975 prior to 2021 revision",
                    payment_due_rule="July 15 and January 15",
                    return_form="Form A",
                    return_due_rule="July 15 and January 15",
                ),
            ),
        },
    ),
    "MP": LWFJurisdictionSpec(
        state_code="MP",
        state_name="Madhya Pradesh",
        is_applicable=True,
        governing_act="Madhya Pradesh Shram Kalyan Nidhi Adhiniyam, 1982",
        establishment_threshold_employees=10,
        supervisory_wage_limit_paise=1_000_000,
        exempt_categories=("MANAGERIAL", "ADMINISTRATIVE", "APPRENTICE"),
        applicable_establishments="Factories and commercial establishments >= 10 employees (₹2,500 establishment employer floor)",
        versions=(
            LWFRateVersion(
                effective_from=date(2025, 1, 1),
                employee_paise=1000,
                employer_paise=5000,
                frequency="SEMI_ANNUAL",
                applicable_months=(6, 12),
                min_establishment_employer_paise=250_000,
                notification="MP Shram Kalyan Nidhi Adhiniyam revision: ₹10 employee / ₹50 employer half-yearly (min ₹2,500 employer floor)",
                payment_due_rule="July 15 (H1 Jun 30) and January 15 (H2 Dec 31)",
                return_form="MP LWB Half-Yearly Return",
                return_due_rule="July 15 and January 15",
            ),
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=1000,
                employer_paise=3000,
                frequency="SEMI_ANNUAL",
                applicable_months=(6, 12),
                notification="MP Shram Kalyan Nidhi historical rate: ₹10 employee / ₹30 employer half-yearly",
                payment_due_rule="July 15 and January 15",
                return_form="MP LWB Half-Yearly Return",
                return_due_rule="July 15 and January 15",
            ),
        ),
    ),
    "MH": LWFJurisdictionSpec(
        state_code="MH",
        state_name="Maharashtra",
        is_applicable=True,
        governing_act="Maharashtra Labour Welfare Fund Act, 1953 & (Amendment) Act, 2024 (Mah. Act XXV of 2024)",
        establishment_threshold_employees=5,
        supervisory_wage_limit_paise=350_000,  # Sec 2(4) supervisory > Rs 3,500
        exempt_categories=("MANAGERIAL", "ADMINISTRATIVE", "APPRENTICE"),
        applicable_establishments="Factories, shops & commercial establishments (>= 5 employees)",
        versions=(
            LWFRateVersion(
                effective_from=date(2024, 3, 18),
                employee_paise=2500,
                employer_paise=7500,
                frequency="SEMI_ANNUAL",
                applicable_months=(6, 12),
                notification="Mah. Act XXV of 2024 (Gazette 2024-03-18): Flat ₹25 employee / ₹75 employer half-yearly",
                payment_due_rule="July 15 (Jun 30 rolls) and January 15 (Dec 31 rolls)",
                return_form="Form A-1 (MLWB Online)",
                return_due_rule="July 31 and January 31",
            ),
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=1200,
                employer_paise=3600,
                frequency="SEMI_ANNUAL",
                applicable_months=(6, 12),
                wage_slabs=(
                    {"min_gross_paise": 0, "max_gross_paise": 300_000, "employee_paise": 600, "employer_paise": 1800},
                    {"min_gross_paise": 300_001, "max_gross_paise": None, "employee_paise": 1200, "employer_paise": 3600},
                ),
                notification="Pre-2024 Bombay LWF Act 1953 (<=₹3,000: ₹6/₹18; >₹3,000: ₹12/₹36 half-yearly)",
                payment_due_rule="July 15 and January 15",
                return_form="Form A-1 (MLWB)",
                return_due_rule="July 31 and January 31",
            ),
        ),
    ),
    "OD": LWFJurisdictionSpec(
        state_code="OD",
        state_name="Odisha",
        is_applicable=True,
        governing_act="Odisha Labour Welfare Fund Act, 2005 & Rules, 2015 (Rule 6(1))",
        establishment_threshold_employees=20,
        requires_establishment_count=True,
        exempt_categories=("MANAGERIAL", "ADMINISTRATIVE", "APPRENTICE"),
        applicable_establishments="Factories and commercial establishments employing 20 or more persons",
        versions=(
            LWFRateVersion(
                effective_from=date(2015, 1, 1),
                employee_paise=1000,
                employer_paise=2000,
                frequency="SEMI_ANNUAL",
                applicable_months=(6, 12),
                notification="Odisha LWF Rules 2015 Rule 6(1): ₹20/₹40 annual paid half-yearly as ₹10 employee / ₹20 employer",
                payment_due_rule="July 15 (Jun 30) and January 15 (Dec 31)",
                return_form="Odisha LWF Half-Yearly Statement",
                return_due_rule="July 15 and January 15",
            ),
        ),
    ),
    "PB": LWFJurisdictionSpec(
        state_code="PB",
        state_name="Punjab",
        is_applicable=True,
        governing_act="Punjab Labour Welfare Fund Act, 1965 Sec 9A",
        establishment_threshold_employees=10,
        exempt_categories=("APPRENTICE",),
        applicable_establishments="Factories and notified establishments",
        versions=(
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=500,
                employer_paise=2000,
                frequency="MONTHLY",
                applicable_months=tuple(range(1, 13)),
                notification="Punjab LWF Act 1965 Sec 9A (₹5 employee / ₹20 employer monthly; 2025 amendment ₹10/₹40 pending final unrevoked gazette commencement)",
                payment_due_rule="Remitted half-yearly by April 15 and October 15",
                return_form="Punjab LWB Form",
                return_due_rule="April 15 and October 15",
            ),
        ),
    ),
    "TN": LWFJurisdictionSpec(
        state_code="TN",
        state_name="Tamil Nadu",
        is_applicable=True,
        governing_act="Tamil Nadu Labour Welfare Fund Act, 1972 & Rule 11-A (G.O.(Ms.) No. 161)",
        establishment_threshold_employees=5,
        supervisory_wage_limit_paise=1_500_000,  # Rs 15,000/month
        exempt_categories=("MANAGERIAL", "ADMINISTRATIVE", "APPRENTICE", "PART_TIME"),
        applicable_establishments="Factories, motor transport, shops & establishments employing >= 5 persons",
        versions=(
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=2000,
                employer_paise=4000,
                frequency="ANNUAL",
                applicable_months=(12,),
                notification="TN LWF Rule 11-A: ₹20 employee / ₹40 employer annual December wages",
                payment_due_rule="On or before January 31 following December 31",
                return_form="Form A (TNLWB)",
                return_due_rule="January 31",
            ),
        ),
    ),
    "TS": LWFJurisdictionSpec(
        state_code="TS",
        state_name="Telangana",
        is_applicable=True,
        governing_act="Telangana Labour Welfare Fund Act, 1987 (adapted from AP Act)",
        establishment_threshold_employees=20,
        supervisory_wage_limit_paise=160_000,  # Rs 1,600/month
        exempt_categories=("MANAGERIAL", "ADMINISTRATIVE", "APPRENTICE", "PART_TIME"),
        applicable_establishments="Factories and shops/commercial establishments >= 20 employees",
        versions=(
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=200,
                employer_paise=500,
                frequency="ANNUAL",
                applicable_months=(12,),
                notification="Telangana LWF Act 1987 Sec 8: ₹2 employee / ₹5 employer annual December wages",
                payment_due_rule="On or before January 31 following December 31",
                return_form="Form D (Telangana LWB)",
                return_due_rule="January 31",
            ),
        ),
    ),
    "WB": LWFJurisdictionSpec(
        state_code="WB",
        state_name="West Bengal",
        is_applicable=True,
        governing_act="West Bengal Labour Welfare Fund Act, 1974",
        establishment_threshold_employees=10,
        supervisory_wage_limit_paise=160_000,  # Rs 1,600/month
        exempt_categories=("MANAGERIAL", "ADMINISTRATIVE", "APPRENTICE"),
        applicable_establishments="Factories and shops/commercial establishments >= 10 employees",
        versions=(
            LWFRateVersion(
                effective_from=date(2024, 1, 1),
                employee_paise=300,
                employer_paise=3000,
                frequency="SEMI_ANNUAL",
                applicable_months=(6, 12),
                notification="WB LWF revision (eff. 2024-01-01): ₹3 employee / ₹30 employer half-yearly",
                payment_due_rule="July 15 (H1) and January 15 (H2)",
                return_form="WB LWB Half-Yearly Form",
                return_due_rule="July 15 and January 15",
            ),
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=300,
                employer_paise=1500,
                frequency="SEMI_ANNUAL",
                applicable_months=(6, 12),
                notification="Historical WB LWF Act 1974: ₹3 employee / ₹15 employer half-yearly",
                payment_due_rule="July 15 and January 15",
                return_form="WB LWB Half-Yearly Form",
                return_due_rule="July 15 and January 15",
            ),
        ),
    ),
    # Union Territories
    "CH": LWFJurisdictionSpec(
        state_code="CH",
        state_name="Chandigarh",
        is_applicable=True,
        governing_act="Punjab Labour Welfare Fund Act, 1965 as extended to UT of Chandigarh",
        establishment_threshold_employees=10,
        exempt_categories=("APPRENTICE",),
        applicable_establishments="Factories and commercial establishments in Chandigarh",
        versions=(
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=500,
                employer_paise=2000,
                frequency="MONTHLY",
                applicable_months=tuple(range(1, 13)),
                notification="Punjab LWF Act extended to UT Chandigarh: ₹5 employee / ₹20 employer monthly",
                payment_due_rule="Remitted half-yearly by April 15 and October 15",
                return_form="Chandigarh LWB Half-Yearly Return",
                return_due_rule="April 15 and October 15",
            ),
        ),
    ),
    "DH": LWFJurisdictionSpec(
        state_code="DH",
        state_name="Dadra and Nagar Haveli and Daman and Diu",
        is_applicable=True,
        governing_act="Dadra and Nagar Haveli and Daman and Diu Labour Welfare Fund Act, 1986 (merged UT adaptation)",
        requires_sub_territory_review=True,
        exempt_categories=("MANAGERIAL", "ADMINISTRATIVE", "APPRENTICE"),
        applicable_establishments="Sub-territory & active collection notification confirmation required (DNH vs Daman & Diu)",
        versions=(
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=0,
                employer_paise=0,
                frequency="NONE",
                applicable_months=(),
                notification="Merged UT requires explicit sub-territory and active collection notification confirmation",
            ),
        ),
        establishment_variants={
            "DNH": (
                LWFRateVersion(
                    effective_from=date(2000, 1, 1),
                    employee_paise=0,
                    employer_paise=0,
                    frequency="NONE",
                    applicable_months=(),
                    notification="DNH sub-territory confirmed with no active LWF collection notified",
                    payment_due_rule="N/A",
                    return_form="N/A",
                    return_due_rule="N/A",
                ),
            ),
            "DD": (
                LWFRateVersion(
                    effective_from=date(2000, 1, 1),
                    employee_paise=6000,
                    employer_paise=18000,
                    frequency="SEMI_ANNUAL",
                    applicable_months=(6, 12),
                    notification="Daman & Diu under adapted 1986 LWF Act/rules (requires CA verification per active UT circular)",
                    payment_due_rule="July 15 and January 15",
                    return_form="UT LWB Statement",
                    return_due_rule="July 15 and January 15",
                ),
            ),
        },
    ),
    "DL": LWFJurisdictionSpec(
        state_code="DL",
        state_name="Delhi",
        is_applicable=True,
        governing_act="Bombay Labour Welfare Fund Act, 1953 as extended to NCT of Delhi",
        establishment_threshold_employees=5,
        supervisory_wage_limit_paise=250_000,  # Rs 2,500/month
        exempt_categories=("MANAGERIAL", "ADMINISTRATIVE", "APPRENTICE"),
        applicable_establishments="Factories and establishments under Delhi Shops & Establishments Act",
        versions=(
            LWFRateVersion(
                effective_from=date(2000, 1, 1),
                employee_paise=75,
                employer_paise=225,
                frequency="SEMI_ANNUAL",
                applicable_months=(6, 12),
                notification="Delhi LWF Schedule: ₹0.75 employee / ₹2.25 employer half-yearly",
                payment_due_rule="July 15 (Jun 30) and January 15 (Dec 31)",
                return_form="Form A (DLWB)",
                return_due_rule="July 15 and January 15",
            ),
        ),
    ),
    # 18 Confirmed Non-Applicable Jurisdictions
    "AR": _non_applicable("AR", "Arunachal Pradesh"),
    "BR": _non_applicable("BR", "Bihar"),
    "HP": _non_applicable("HP", "Himachal Pradesh"),
    "JH": _non_applicable("JH", "Jharkhand"),
    "JK": _non_applicable("JK", "Jammu and Kashmir"),
    "LA": _non_applicable("LA", "Ladakh"),
    "MN": _non_applicable("MN", "Manipur"),
    "ML": _non_applicable("ML", "Meghalaya"),
    "MZ": _non_applicable("MZ", "Mizoram"),
    "NL": _non_applicable("NL", "Nagaland"),
    "RJ": _non_applicable("RJ", "Rajasthan"),
    "SK": _non_applicable("SK", "Sikkim"),
    "TR": _non_applicable("TR", "Tripura"),
    "UP": _non_applicable("UP", "Uttar Pradesh"),
    "UK": _non_applicable("UK", "Uttarakhand"),
    "AN": _non_applicable("AN", "Andaman and Nicobar Islands"),
    "LD": _non_applicable("LD", "Lakshadweep"),
    "PY": _non_applicable("PY", "Puducherry"),
}


def resolve_lwf_version(
    code: str,
    on_date: date,
    *,
    establishment_type: Optional[str] = None,
    sub_territory: Optional[str] = None,
) -> tuple[LWFJurisdictionSpec, LWFRateVersion]:
    """Return the applicable LWFJurisdictionSpec and effective LWFRateVersion."""
    spec = LWF_CATALOG.get(code)
    if spec is None:
        raise ValueError(f"LWF rules missing for jurisdiction {code}; statutory review required.")

    versions = spec.versions
    if spec.requires_sub_territory_review:
        sub = (sub_territory or "").strip().upper()
        if sub in {"DN", "DNH", "DADRA AND NAGAR HAVELI"}:
            sub = "DNH"
        elif sub in {"DD", "DAMAN", "DIU", "DAMAN AND DIU"}:
            sub = "DD"
        if not spec.establishment_variants or sub not in spec.establishment_variants:
            raise ValueError(
                f"LWF rules missing confirmed sub_territory ('DNH' or 'DD') for jurisdiction {code}; statutory review required."
            )
        versions = spec.establishment_variants[sub]
    elif spec.requires_establishment_category:
        cat = (establishment_type or "").strip().upper()
        if cat in {"SHOPS", "SHOP", "COMMERCIAL", "IT", "SERVICES", "ESTABLISHMENT", "SHOPS_COMMERCIAL"}:
            cat_key = "SHOPS_COMMERCIAL" if "SHOPS_COMMERCIAL" in (spec.establishment_variants or {}) else "COMMERCIAL"
        elif cat in {"FACTORY", "FACTORIES", "MANUFACTURING", "PLANTATION", "MTU"}:
            cat_key = "FACTORY"
        else:
            cat_key = cat
        if not spec.establishment_variants or cat_key not in spec.establishment_variants:
            raise ValueError(
                f"LWF rules missing confirmed establishment_type for jurisdiction {code}; statutory review required."
            )
        versions = spec.establishment_variants[cat_key]

    matching = [v for v in versions if v.effective_from <= on_date]
    if matching:
        chosen = max(matching, key=lambda v: v.effective_from)
    elif versions:
        # Earliest known statutory version when querying an older historical date.
        chosen = min(versions, key=lambda v: v.effective_from)
    else:
        raise ValueError(f"LWF rate version missing for jurisdiction {code}; statutory review required.")
    return spec, chosen


def evaluate_lwf_from_spec(
    *,
    code: str,
    gross_monthly_paise: int,
    month: int,
    on_date: date,
    selected_rule: Any = None,
    rule_value_fn: Any,
    amount_paise_fn: Any,
    establishment_type: Optional[str] = None,
    establishment_employee_count: Optional[int] = None,
    sub_territory: Optional[str] = None,
    employee_category: Optional[str] = None,
    is_apprentice: bool = False,
    is_part_time: bool = False,
    is_managerial: Optional[bool] = None,
    is_supervisory: Optional[bool] = None,
    raw_state: Optional[str] = None,
) -> dict[str, Any]:
    """Evaluate LWF using custom tenant/state rule overrides first, else official catalog."""
    if not 1 <= int(month) <= 12:
        raise ValueError("LWF month must be between 1 and 12.")

    gross = max(0, int(gross_monthly_paise or 0))
    if establishment_employee_count is not None and int(establishment_employee_count) < 0:
        raise ValueError("establishment_employee_count cannot be negative.")
    spec = LWF_CATALOG.get(code)
    if spec is None and selected_rule is None:
        raise ValueError(f"LWF rules missing for jurisdiction {code}; statutory review required.")

    rule_origin = str(rule_value_fn(selected_rule, "rule_origin", default="") or "").upper()
    rule_company_id = rule_value_fn(selected_rule, "company_id", default=None)
    rule_version = rule_value_fn(selected_rule, "rule_version", default=None)
    rule_source_ref = rule_value_fn(selected_rule, "source_reference", default=None)

    inferred_sub = sub_territory
    if code == "DH" and not inferred_sub and raw_state:
        raw_upper = raw_state.strip().upper()
        if raw_upper in {"DN", "DNH", "DADRA AND NAGAR HAVELI"}:
            inferred_sub = "DNH"
        elif raw_upper in {"DD", "DAMAN AND DIU"}:
            inferred_sub = "DD"

    if selected_rule is not None and spec is None:
        # Unknown jurisdiction with explicit reviewed DB rule: validate all mandatory fields exist.
        for field in ("lwf_employee_paise", "lwf_employer_paise", "lwf_frequency", "lwf_applicable_months"):
            if rule_value_fn(selected_rule, field, default=None) is None:
                raise ValueError(f"Explicit {field} required for jurisdiction {code}.")

    # Resolve official version only if no selected_rule bypasses conditional checks, or when safe.
    version: Optional[LWFRateVersion] = None
    if spec is not None:
        if selected_rule is None and spec.requires_establishment_count and establishment_employee_count is None:
            raise ValueError(
                f"LWF rules missing confirmed establishment_employee_count (>={spec.establishment_threshold_employees} threshold) "
                f"for jurisdiction {code}; statutory review required."
            )
        if selected_rule is None:
            _, version = resolve_lwf_version(
                code, on_date, establishment_type=establishment_type, sub_territory=inferred_sub
            )
        else:
            # With explicit rule row, fall back safely without raising conditional category errors.
            try:
                _, version = resolve_lwf_version(
                    code, on_date, establishment_type=establishment_type or "COMMERCIAL", sub_territory=inferred_sub or "DNH"
                )
            except ValueError:
                version = spec.versions[0] if spec.versions else None

    frequency = str(
        rule_value_fn(
            selected_rule, "lwf_frequency", "frequency",
            default=(version.frequency if version else "MONTHLY"),
        )
    ).upper()
    months = rule_value_fn(selected_rule, "lwf_applicable_months", "applicable_months", default=None)
    if months is None:
        months = list(version.applicable_months) if version is not None else []
    applicable_month = int(month) in {int(m) for m in months}

    employee = rule_value_fn(selected_rule, "lwf_employee_paise", "employee_lwf_paise", default=None)
    employer = rule_value_fn(selected_rule, "lwf_employer_paise", "employer_lwf_paise", default=None)
    if employee is None:
        employee = version.employee_paise if version else 0
    if employer is None:
        employer = version.employer_paise if version else 0

    # Auto-upgrade obsolete default seeds only when the DB row is marked as legacy
    # seed data or exactly matches an older bundled statutory / 907a migration seed.
    corrected_seed = False
    if selected_rule is not None and spec is not None and version is not None:
        row_date = rule_value_fn(selected_rule, "effective_from")
        months_tuple = tuple(sorted({int(m) for m in months}))
        emp_int = int(amount_paise_fn(employee, paise=True))
        er_int = int(amount_paise_fn(employer, paise=True))
        is_legacy_907a = (
            rule_origin == "LEGACY_2020_SEED"
            or (
                rule_company_id is None
                and isinstance(row_date, date)
                and row_date <= date(2020, 1, 1) <= version.effective_from <= on_date
                and (code, emp_int, er_int, frequency, months_tuple) in _LEGACY_907A_LWF_SIGNATURES
            )
        )
        matches_prev_version = False
        if isinstance(row_date, date) and row_date < version.effective_from <= on_date:
            _, prev_version = resolve_lwf_version(
                code, row_date,
                establishment_type=establishment_type or ("SHOPS_COMMERCIAL" if code == "KL" else "COMMERCIAL"),
                sub_territory=inferred_sub or "DNH",
            )
            if prev_version != version and (
                emp_int, er_int, frequency, list(months_tuple),
            ) == (
                prev_version.employee_paise,
                prev_version.employer_paise,
                prev_version.frequency,
                sorted(prev_version.applicable_months),
            ):
                matches_prev_version = True
        if is_legacy_907a or matches_prev_version:
            employee = version.employee_paise
            employer = version.employer_paise
            frequency = version.frequency
            months = list(version.applicable_months)
            applicable_month = int(month) in {int(m) for m in months}
            corrected_seed = True

    employee_paise = amount_paise_fn(employee, paise=True)
    employer_paise = amount_paise_fn(employer, paise=True)

    # Slab-based LWF (e.g., Gujarat <=3000 vs >3000, pre-2024 Maharashtra) only when no custom flat amount overrides defaults.
    if version is not None and version.wage_slabs and (selected_rule is None or corrected_seed):
        for slab in version.wage_slabs:
            smin = int(slab["min_gross_paise"])
            smax = slab.get("max_gross_paise")
            if gross >= smin and (smax is None or gross <= int(smax)):
                employee_paise = int(slab["employee_paise"])
                employer_paise = int(slab["employer_paise"])
                break

    # Percentage + cap LWF (Haryana)
    emp_rate = rule_value_fn(
        selected_rule, "lwf_employee_rate", "employee_rate",
        default=(version.employee_rate if version else None),
    )
    if emp_rate is not None:
        employee_paise = round_to_rupee_paise(Decimal(gross) * as_decimal(emp_rate))
        cap = rule_value_fn(
            selected_rule, "lwf_employee_cap_paise", "employee_cap_paise",
            default=(version.employee_cap_paise if version else None),
        )
        if corrected_seed and version is not None:
            cap = version.employee_cap_paise
        if cap is not None:
            employee_paise = min(employee_paise, amount_paise_fn(cap, paise=True))
        mult = version.employer_multiplier if version else 2
        employer_paise = employee_paise * mult
        employer_cap = rule_value_fn(
            selected_rule, "lwf_employer_cap_paise", "employer_cap_paise",
            default=(version.employer_cap_paise if version else None),
        )
        if corrected_seed and version is not None:
            employer_cap = version.employer_cap_paise
        if employer_cap is not None:
            employer_paise = min(employer_paise, amount_paise_fn(employer_cap, paise=True))

    # Applicability and statutory exemptions (preserved audit reasons)
    exempt_reason: Optional[str] = None
    cat_norm = (employee_category or "").strip().upper()
    if is_apprentice or cat_norm == "APPRENTICE":
        if spec and "APPRENTICE" in spec.exempt_categories:
            exempt_reason = "APPRENTICE_EXEMPT"
    elif is_part_time or cat_norm in {"PART_TIME", "PART-TIME"}:
        if spec and "PART_TIME" in spec.exempt_categories:
            exempt_reason = "PART_TIME_EXEMPT"
    elif is_managerial or cat_norm in {"MANAGERIAL", "MANAGER", "ADMINISTRATIVE", "ADMIN"}:
        if spec and ("MANAGERIAL" in spec.exempt_categories or "ADMINISTRATIVE" in spec.exempt_categories):
            exempt_reason = "MANAGERIAL_ADMINISTRATIVE_EXEMPT"
    elif is_supervisory or cat_norm in {"SUPERVISORY", "SUPERVISOR"}:
        if spec and "SUPERVISORY" in spec.exempt_categories:
            exempt_reason = "SUPERVISORY_EXEMPT"
        elif spec and spec.supervisory_wage_limit_paise is not None and gross > spec.supervisory_wage_limit_paise:
            exempt_reason = f"SUPERVISORY_ABOVE_{spec.supervisory_wage_limit_paise}_PAISE"

    effective_threshold: Optional[int] = None
    if version is not None and version.establishment_threshold_employees is not None:
        effective_threshold = version.establishment_threshold_employees
    elif spec is not None:
        effective_threshold = spec.establishment_threshold_employees

    est_norm = (establishment_type or "").strip().upper()
    if est_norm in _EXEMPT_ESTABLISHMENT_TYPES:
        exempt_reason = "EXEMPT_ESTABLISHMENT_CATEGORY"

    is_statutory_rule_source = (
        selected_rule is None
        or corrected_seed
        or rule_origin in {"LEGACY_2020_SEED", "STATUTORY_CATALOG_SEED"}
        or (rule_company_id is None and bool(rule_value_fn(selected_rule, "needs_ca_validation", default=True)))
    )
    matches_catalog_amounts = (
        version is not None
        and employee_paise == version.employee_paise
        and employer_paise == version.employer_paise
        and frequency == version.frequency
    )
    if (
        exempt_reason is None
        and spec is not None
        and establishment_employee_count is not None
        and effective_threshold is not None
        and int(establishment_employee_count) < effective_threshold
        and (is_statutory_rule_source or matches_catalog_amounts)
    ):
        exempt_reason = f"ESTABLISHMENT_BELOW_{effective_threshold}_EMPLOYEES"

    if gross <= 0 or not applicable_month or exempt_reason is not None:
        employee_paise = 0
        employer_paise = 0

    catalog_rule_version = (
        f"{code}-LWF-{version.effective_from.isoformat()}" if version is not None else f"{code}-LWF-CUSTOM"
    )
    return {
        "employee_lwf_paise": employee_paise,
        "employer_lwf_paise": employer_paise,
        "is_applicable": bool(employee_paise + employer_paise),
        "jurisdiction_applicable": bool(spec.is_applicable) if spec is not None else True,
        "state": code,
        "state_code": code,
        "state_name": spec.state_name if spec is not None else rule_value_fn(selected_rule, "state_name", default=code),
        "month": int(month),
        "frequency": frequency,
        "applicable_months": sorted({int(m) for m in months}),
        "exempt_reason": exempt_reason,
        "establishment_threshold_employees": effective_threshold,
        "rule_version": str(rule_version) if rule_version else catalog_rule_version,
        "source_reference": str(rule_source_ref) if rule_source_ref else (version.notification if version else None),
        "rule_origin": rule_origin or ("STATUTORY_CATALOG_SEED" if selected_rule is None else "CUSTOM_OVERRIDE"),
        "notification": version.notification if version else None,
        "governing_act": spec.governing_act if spec is not None else None,
        "payment_due_rule": version.payment_due_rule if version else None,
        "return_form": version.return_form if version else None,
        "return_due_rule": version.return_due_rule if version else None,
        "effective_from": version.effective_from.isoformat() if version else None,
        "min_establishment_employer_paise": version.min_establishment_employer_paise if version else 0,
        "used_corrected_seed": corrected_seed,
        "needs_ca_validation": corrected_seed or bool(rule_value_fn(selected_rule, "needs_ca_validation", default=True)),
        "rule_id": str(rule_value_fn(selected_rule, "id", default="")) or None,
    }
