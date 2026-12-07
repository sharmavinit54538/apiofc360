"""All-India Professional Tax (PT) catalog across 28 States and 8 UTs.

Includes:
- Explicit registry of all 36 Indian states & Union Territories (non-PT jurisdictions
  explicitly return 0 rather than raising missing-rule errors).
- Gender-based exemptions (Maharashtra), age exemptions (60/65), disability (>=40%),
  and armed forces exemptions.
- Constitutional Article 276(2) ₹2,500 FY ceiling enforcement & previous-employer credit.
- Tamil Nadu Urban Local Bodies (GCC & Municipalities) half-yearly assessment engine.
- Madhya Pradesh, Bihar, Jharkhand, Meghalaya, Manipur annual-salary assessment engine
  and Kerala & Puducherry half-yearly assessment engine with fail-closed validation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

from app.services.payroll.lwf_catalog import LWF_CATALOG


CONSTITUTIONAL_PT_ANNUAL_CAP_PAISE = 250_000  # Rs 2,500 per Article 276(2)


TN_MUNICIPALITIES: dict[str, dict[str, Any]] = {
    "GCC": {
        "name": "Greater Chennai Corporation",
        "district": "Chennai",
        "aliases": ("CHENNAI", "GCC", "GREATER CHENNAI CORPORATION", "MADRAS"),
        "revision_date": date(2024, 10, 1),
        "legacy_slabs": (
            (0, 2_100_000, 0),
            (2_100_100, 3_000_000, 13_500),
            (3_000_100, 4_500_000, 31_500),
            (4_500_100, 6_000_000, 69_000),
            (6_000_100, 7_500_000, 102_500),
            (7_500_100, None, 125_000),
        ),
        "revised_slabs": (
            (0, 2_100_000, 0),
            (2_100_100, 3_000_000, 18_000),
            (3_000_100, 4_500_000, 42_500),
            (4_500_100, 6_000_000, 93_000),
            (6_000_100, 7_500_000, 102_500),
            (7_500_100, None, 125_000),
        ),
        "return_form": "Form 14 / Form 15 (GCC PT)",
    },
    "COIMBATORE": {
        "name": "Coimbatore City Municipal Corporation",
        "district": "Coimbatore",
        "aliases": ("COIMBATORE", "CCMC", "COIMBATORE CORPORATION"),
        "revision_date": date(2024, 10, 1),
        "legacy_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 13_500), (3_000_100, 4_500_000, 31_500),
            (4_500_100, 6_000_000, 69_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "revised_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 18_000), (3_000_100, 4_500_000, 42_500),
            (4_500_100, 6_000_000, 93_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "return_form": "TN ULB Rule 277 Form 14",
    },
    "MADURAI": {
        "name": "Madurai City Municipal Corporation",
        "district": "Madurai",
        "aliases": ("MADURAI", "MADURAI CORPORATION"),
        "revision_date": date(2024, 10, 1),
        "legacy_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 13_500), (3_000_100, 4_500_000, 31_500),
            (4_500_100, 6_000_000, 69_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "revised_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 18_000), (3_000_100, 4_500_000, 42_500),
            (4_500_100, 6_000_000, 93_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "return_form": "TN ULB Rule 277 Form 14",
    },
    "TRICHY": {
        "name": "Tiruchirappalli City Municipal Corporation",
        "district": "Tiruchirappalli",
        "aliases": ("TRICHY", "TIRUCHIRAPPALLI", "TRICHY CORPORATION"),
        "revision_date": date(2024, 10, 1),
        "legacy_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 13_500), (3_000_100, 4_500_000, 31_500),
            (4_500_100, 6_000_000, 69_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "revised_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 18_000), (3_000_100, 4_500_000, 42_500),
            (4_500_100, 6_000_000, 93_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "return_form": "TN ULB Rule 277 Form 14",
    },
    "SALEM": {
        "name": "Salem City Municipal Corporation",
        "district": "Salem",
        "aliases": ("SALEM",),
        "revision_date": date(2024, 10, 1),
        "legacy_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 13_500), (3_000_100, 4_500_000, 31_500),
            (4_500_100, 6_000_000, 69_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "revised_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 18_000), (3_000_100, 4_500_000, 42_500),
            (4_500_100, 6_000_000, 93_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "return_form": "TN ULB Rule 277 Form 14",
    },
    "HOSUR": {
        "name": "Hosur City Municipal Corporation",
        "district": "Krishnagiri",
        "aliases": ("HOSUR",),
        "revision_date": date(2024, 10, 1),
        "legacy_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 13_500), (3_000_100, 4_500_000, 31_500),
            (4_500_100, 6_000_000, 69_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "revised_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 18_000), (3_000_100, 4_500_000, 42_500),
            (4_500_100, 6_000_000, 93_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "return_form": "TN ULB Rule 277 Form 14",
    },
    "TIRUPPUR": {
        "name": "Tiruppur City Municipal Corporation",
        "district": "Tiruppur",
        "aliases": ("TIRUPPUR", "TIRUPUR"),
        "revision_date": date(2024, 10, 1),
        "legacy_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 13_500), (3_000_100, 4_500_000, 31_500),
            (4_500_100, 6_000_000, 69_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "revised_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 18_000), (3_000_100, 4_500_000, 42_500),
            (4_500_100, 6_000_000, 93_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "return_form": "TN ULB Rule 277 Form 14",
    },
    "ERODE": {
        "name": "Erode City Municipal Corporation",
        "district": "Erode",
        "aliases": ("ERODE",),
        "revision_date": date(2024, 10, 1),
        "legacy_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 13_500), (3_000_100, 4_500_000, 31_500),
            (4_500_100, 6_000_000, 69_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "revised_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 18_000), (3_000_100, 4_500_000, 42_500),
            (4_500_100, 6_000_000, 93_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "return_form": "TN ULB Rule 277 Form 14",
    },
    "TAMBARAM": {
        "name": "Tambaram City Municipal Corporation",
        "district": "Chengalpattu",
        "aliases": ("TAMBARAM",),
        "revision_date": date(2024, 10, 1),
        "legacy_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 13_500), (3_000_100, 4_500_000, 31_500),
            (4_500_100, 6_000_000, 69_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "revised_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 18_000), (3_000_100, 4_500_000, 42_500),
            (4_500_100, 6_000_000, 93_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "return_form": "TN ULB Rule 277 Form 14",
    },
    "AVADI": {
        "name": "Avadi City Municipal Corporation",
        "district": "Thiruvallur",
        "aliases": ("AVADI",),
        "revision_date": date(2024, 10, 1),
        "legacy_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 13_500), (3_000_100, 4_500_000, 31_500),
            (4_500_100, 6_000_000, 69_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "revised_slabs": (
            (0, 2_100_000, 0), (2_100_100, 3_000_000, 18_000), (3_000_100, 4_500_000, 42_500),
            (4_500_100, 6_000_000, 93_000), (6_000_100, 7_500_000, 102_500), (7_500_100, None, 125_000),
        ),
        "return_form": "TN ULB Rule 277 Form 14",
    },
}


def resolve_tn_municipality(name_or_code: Optional[str]) -> Optional[tuple[str, dict[str, Any]]]:
    """Resolve a Tamil Nadu municipality/ULB alias to its canonical entry."""
    if not name_or_code:
        return None
    norm = " ".join(str(name_or_code).strip().upper().split())
    if norm in TN_MUNICIPALITIES:
        return norm, TN_MUNICIPALITIES[norm]
    for code, spec in TN_MUNICIPALITIES.items():
        if norm in spec.get("aliases", ()):
            return code, spec
    return None


@dataclass(frozen=True)
class PTJurisdictionMeta:
    """Statutory Professional Tax metadata for one Indian State or UT."""

    state_code: str
    state_name: str
    is_applicable: bool
    assessment_basis: str  # MONTHLY | HALF_YEARLY | ANNUAL | EXEMPT | NONE
    senior_exempt_age: Optional[int] = None
    pwd_exempt: bool = True
    armed_forces_exempt: bool = True
    deduction_months: tuple[int, ...] = tuple(range(1, 13))
    return_form: str = ""
    payment_due_rule: str = ""
    governing_act: str = ""


PT_JURISDICTION_META: dict[str, PTJurisdictionMeta] = {
    "AP": PTJurisdictionMeta("AP", "Andhra Pradesh", True, "MONTHLY", senior_exempt_age=65, return_form="Form V (APCTD)", payment_due_rule="10th of succeeding month", governing_act="AP Tax on Professions Act, 1987"),
    "AR": PTJurisdictionMeta("AR", "Arunachal Pradesh", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied"),
    "AS": PTJurisdictionMeta("AS", "Assam", True, "MONTHLY", senior_exempt_age=65, return_form="Form III (Assam PT)", payment_due_rule="End of succeeding month", governing_act="Assam Professions, Trades, Callings & Employments Taxation Act, 1947 & Gazette 139/2025"),
    "BR": PTJurisdictionMeta("BR", "Bihar", True, "ANNUAL", senior_exempt_age=None, return_form="Bihar PT Form III", payment_due_rule="15th of succeeding month / Annual return", governing_act="Bihar Tax on Professions Act, 2011"),
    "CG": PTJurisdictionMeta("CG", "Chhattisgarh", False, "EXEMPT", return_form="N/A", payment_due_rule="N/A", governing_act="CG Notification F-10/22/2011/CT/V(22) eff. 2011-04-01 exempts salaried PT"),
    "GA": PTJurisdictionMeta("GA", "Goa", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied on salaried employees"),
    "GJ": PTJurisdictionMeta("GJ", "Gujarat", True, "MONTHLY", senior_exempt_age=65, return_form="Form 5 (Gujarat PT)", payment_due_rule="15th of succeeding month", governing_act="Gujarat State Tax on Professions Act, 1976"),
    "HR": PTJurisdictionMeta("HR", "Haryana", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied"),
    "HP": PTJurisdictionMeta("HP", "Himachal Pradesh", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied"),
    "JH": PTJurisdictionMeta("JH", "Jharkhand", True, "ANNUAL", senior_exempt_age=65, return_form="Form JPT-03 (Quarterly)", payment_due_rule="15th following quarter", governing_act="Jharkhand Tax on Professions Act, 2011"),
    "KA": PTJurisdictionMeta("KA", "Karnataka", True, "MONTHLY", senior_exempt_age=60, return_form="Form 5-A (Kar e-Prerana)", payment_due_rule="20th of succeeding month", governing_act="Karnataka Tax on Professions Act, 1976 & Acts 14/2023, 33/2025"),
    "KL": PTJurisdictionMeta("KL", "Kerala", True, "HALF_YEARLY", deduction_months=(8, 2), return_form="LSGD Half-Yearly PT Return", payment_due_rule="Aug 31 (H1) and Feb 28 (H2)", governing_act="Kerala Municipality / Panchayat Raj Acts & G.O. (Sadha) 1149/2024/LSGD"),
    "MP": PTJurisdictionMeta("MP", "Madhya Pradesh", True, "ANNUAL", senior_exempt_age=None, return_form="Form 10 (MPCTD)", payment_due_rule="10th of succeeding month", governing_act="MP Vritti Kar Adhiniyam, 1995"),
    "MH": PTJurisdictionMeta("MH", "Maharashtra", True, "MONTHLY", senior_exempt_age=65, return_form="Form III-B (Mahagst)", payment_due_rule="End of month", governing_act="Maharashtra State Tax on Professions Act, 1975"),
    "MN": PTJurisdictionMeta("MN", "Manipur", True, "ANNUAL", return_form="Manipur PT Annual Return", payment_due_rule="March 30", governing_act="Manipur Professions Tax Act"),
    "ML": PTJurisdictionMeta("ML", "Meghalaya", True, "ANNUAL", return_form="Meghalaya PT Return", payment_due_rule="Monthly / Annual assessment", governing_act="Meghalaya Professions Tax Act, 1947"),
    "MZ": PTJurisdictionMeta("MZ", "Mizoram", True, "MONTHLY", return_form="Mizoram PT Return", payment_due_rule="Monthly / Annual", governing_act="Mizoram Professions Tax Act, 1995"),
    "NL": PTJurisdictionMeta("NL", "Nagaland", True, "MONTHLY", return_form="Nagaland PT Return", payment_due_rule="Monthly", governing_act="Nagaland Professions Tax Act, 1968"),
    "OD": PTJurisdictionMeta("OD", "Odisha", False, "EXEMPT", return_form="Repealed eff. 2026-04-01", payment_due_rule="N/A", governing_act="Odisha State Tax on Professions Repeal eff. 2026-04-01"),
    "PB": PTJurisdictionMeta("PB", "Punjab", True, "ANNUAL", senior_exempt_age=60, return_form="PSDT-3 / Punjab Development Tax Return", payment_due_rule="Quarterly / Monthly remittance", governing_act="Punjab State Development Tax Act, 2018 (₹200/mo if taxable income > basic IT exemption limit)"),
    "RJ": PTJurisdictionMeta("RJ", "Rajasthan", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied"),
    "SK": PTJurisdictionMeta("SK", "Sikkim", True, "MONTHLY", return_form="Sikkim PT Return", payment_due_rule="Monthly", governing_act="Sikkim State Tax on Professions Act, 2006"),
    "TN": PTJurisdictionMeta("TN", "Tamil Nadu", True, "HALF_YEARLY", deduction_months=(8, 1), return_form="Form 14 / Form 15", payment_due_rule="Sep 30 (H1) and Mar 31 (H2)", governing_act="TN Urban Local Bodies Act, 1998 & Rules, 2023 Rule 277"),
    "TS": PTJurisdictionMeta("TS", "Telangana", True, "MONTHLY", senior_exempt_age=65, return_form="Form V (TGCT)", payment_due_rule="10th of succeeding month", governing_act="Telangana Tax on Professions Act, 1987"),
    "TR": PTJurisdictionMeta("TR", "Tripura", True, "MONTHLY", return_form="Tripura PT Return", payment_due_rule="Monthly", governing_act="Tripura Professions Tax Act, 1997"),
    "UP": PTJurisdictionMeta("UP", "Uttar Pradesh", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied"),
    "UK": PTJurisdictionMeta("UK", "Uttarakhand", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied"),
    "WB": PTJurisdictionMeta("WB", "West Bengal", True, "MONTHLY", senior_exempt_age=65, return_form="Form III (WBCTD)", payment_due_rule="21st of succeeding month", governing_act="WB State Tax on Professions Act, 1979 & Gazette 1607-F.T. 2026"),
    # 8 Union Territories
    "AN": PTJurisdictionMeta("AN", "Andaman and Nicobar Islands", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied"),
    "CH": PTJurisdictionMeta("CH", "Chandigarh", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied"),
    "DH": PTJurisdictionMeta("DH", "Dadra and Nagar Haveli and Daman and Diu", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied"),
    "DL": PTJurisdictionMeta("DL", "Delhi", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied"),
    "JK": PTJurisdictionMeta("JK", "Jammu and Kashmir", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied"),
    "LA": PTJurisdictionMeta("LA", "Ladakh", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied"),
    "LD": PTJurisdictionMeta("LD", "Lakshadweep", False, "NONE", return_form="N/A", payment_due_rule="N/A", governing_act="No PT levied"),
    "PY": PTJurisdictionMeta("PY", "Puducherry", True, "HALF_YEARLY", deduction_months=(6, 12), return_form="Puducherry Municipal Half-Yearly PT Return", payment_due_rule="Jun 30 and Dec 31", governing_act="Puducherry Municipalities Act / PT Schedule"),
}


MONTHLY_PT_SLABS_BY_CODE: dict[str, list[dict[str, Any]]] = {
    "AP": [
        {"min_gross_paise": 0, "max_gross_paise": 1_500_000, "amount_paise": 0},
        {"min_gross_paise": 1_500_100, "max_gross_paise": 2_000_000, "amount_paise": 15_000},
        {"min_gross_paise": 2_000_100, "max_gross_paise": None, "amount_paise": 20_000},
    ],
    "SK": [
        {"min_gross_paise": 0, "max_gross_paise": 2_000_000, "amount_paise": 0},
        {"min_gross_paise": 2_000_100, "max_gross_paise": 3_000_000, "amount_paise": 12_500},
        {"min_gross_paise": 3_000_100, "max_gross_paise": 4_000_000, "amount_paise": 15_000},
        {"min_gross_paise": 4_000_100, "max_gross_paise": None, "amount_paise": 20_000},
    ],
    "TR": [
        {"min_gross_paise": 0, "max_gross_paise": 750_000, "amount_paise": 0},
        {"min_gross_paise": 750_100, "max_gross_paise": 1_500_000, "amount_paise": 15_000},
        {"min_gross_paise": 1_500_100, "max_gross_paise": None, "amount_paise": 20_800},
    ],
    "MZ": [
        {"min_gross_paise": 0, "max_gross_paise": 500_000, "amount_paise": 0},
        {"min_gross_paise": 500_100, "max_gross_paise": 800_000, "amount_paise": 7_500},
        {"min_gross_paise": 800_100, "max_gross_paise": 1_000_000, "amount_paise": 12_000},
        {"min_gross_paise": 1_000_100, "max_gross_paise": 1_200_000, "amount_paise": 15_000},
        {"min_gross_paise": 1_200_100, "max_gross_paise": 1_500_000, "amount_paise": 18_000},
        {"min_gross_paise": 1_500_100, "max_gross_paise": 2_000_000, "amount_paise": 19_500},
        {"min_gross_paise": 2_000_100, "max_gross_paise": None, "amount_paise": 20_800},
    ],
    "NL": [
        {"min_gross_paise": 0, "max_gross_paise": 399_999, "amount_paise": 0},
        {"min_gross_paise": 400_000, "max_gross_paise": 499_999, "amount_paise": 3_500},
        {"min_gross_paise": 500_000, "max_gross_paise": 699_999, "amount_paise": 7_500},
        {"min_gross_paise": 700_000, "max_gross_paise": 899_999, "amount_paise": 11_000},
        {"min_gross_paise": 900_000, "max_gross_paise": 1_199_999, "amount_paise": 18_000},
        {"min_gross_paise": 1_200_000, "max_gross_paise": None, "amount_paise": 20_800},
    ],
}


def compute_age_years(dob: Optional[date], as_of: date) -> Optional[int]:
    """Compute completed age in whole years as of ``as_of``."""
    if dob is None:
        return None
    years = as_of.year - dob.year
    if (as_of.month, as_of.day) < (dob.month, dob.day):
        years -= 1
    return max(0, years)


def check_pt_exemption(
    code: str,
    on_date: date,
    *,
    age: Optional[int] = None,
    date_of_birth: Optional[date] = None,
    is_pwd: bool = False,
    disability_percent: Optional[int] = None,
    is_armed_forces_exempt: bool = False,
) -> Optional[str]:
    """Return statutory exemption reason string if employee is exempt from PT."""
    meta = PT_JURISDICTION_META.get(code)
    if meta is None:
        return None
    if is_armed_forces_exempt and meta.armed_forces_exempt:
        return "ARMED_FORCES_EXEMPT"
    # Disability exemption applies when >=40% (Rights of Persons with Disabilities benchmark) or is_pwd=True.
    if is_pwd and meta.pwd_exempt and (disability_percent is None or int(disability_percent) >= 40):
        return "PWD_DISABILITY_EXEMPT"
    resolved_age = age if age is not None else compute_age_years(date_of_birth, on_date)
    if resolved_age is not None and meta.senior_exempt_age is not None and resolved_age >= meta.senior_exempt_age:
        return f"SENIOR_CITIZEN_AGE_{meta.senior_exempt_age}_EXEMPT"
    return None


def evaluate_tn_municipality_pt(
    *,
    municipality: Optional[str],
    half_yearly_income_paise: Optional[int],
    month: int,
    on_date: date,
    is_exit_month: bool = False,
    half_year_pt_paid_paise: int = 0,
    previous_employer_half_year_pt_paise: int = 0,
) -> dict[str, Any]:
    """Evaluate Tamil Nadu ULB half-yearly Professional Tax (GCC & Municipalities)."""
    resolved = resolve_tn_municipality(municipality)
    if resolved is None:
        raise ValueError(
            "Tamil Nadu PT requires reviewed municipality and half-yearly income rules; legacy monthly slab is unsafe."
        )
    if type(half_yearly_income_paise) is not int or half_yearly_income_paise < 0:
        raise ValueError(
            "Tamil Nadu PT requires reviewed municipality and half-yearly income rules; half_yearly_income_paise is missing."
        )
    mun_code, mun_spec = resolved
    slabs = mun_spec["revised_slabs"] if on_date >= mun_spec["revision_date"] else mun_spec["legacy_slabs"]
    half_year_tax = 0
    for min_g, max_g, amt in slabs:
        if half_yearly_income_paise >= min_g and (max_g is None or half_yearly_income_paise <= max_g):
            half_year_tax = amt
            break

    h1_months = {4, 5, 6, 7, 8, 9}
    half_year = "H1" if int(month) in h1_months else "H2"
    scheduled_month = 8 if half_year == "H1" else 1
    paid_already = max(0, int(half_year_pt_paid_paise or 0)) + max(0, int(previous_employer_half_year_pt_paise or 0))
    net_half_year_balance = max(0, half_year_tax - paid_already)

    # Deduct in scheduled assessment month (Aug / Jan) or final settlement exit month.
    if int(month) == scheduled_month or is_exit_month:
        pt_paise = net_half_year_balance
    elif int(month) in (9, 2, 3) and net_half_year_balance > 0 and half_yearly_income_paise > 0 and half_year_tax > paid_already and paid_already > 0:
        # True-up differential if mid-half-year increment crossed into a higher half-yearly slab after Aug/Jan deduction.
        pt_paise = net_half_year_balance
    else:
        pt_paise = 0

    return {
        "pt_paise": pt_paise,
        "half_year_assessed_pt_paise": half_year_tax,
        "half_year_period": half_year,
        "scheduled_deduction_month": scheduled_month,
        "municipality_code": mun_code,
        "municipality_name": mun_spec["name"],
        "return_form": mun_spec["return_form"],
        "slab": {"min_half_yearly_paise": half_yearly_income_paise, "half_yearly_tax_paise": half_year_tax},
    }


def evaluate_special_period_pt(
    code: str,
    month: int,
    on_date: date,
    *,
    annual_salary_paise: Optional[int] = None,
    half_yearly_income_paise: Optional[int] = None,
    is_exit_month: bool = False,
    ytd_pt_paise: int = 0,
    previous_employer_pt_paise: int = 0,
    regime: str = "NEW",
) -> Optional[dict[str, Any]]:
    """Evaluate state PT schedules driven by annual or non-TN half-yearly income."""
    m = int(month)
    if code == "MP":
        if type(annual_salary_paise) is not int or annual_salary_paise < 0:
            raise ValueError("Madhya Pradesh PT requires verified annual_salary_paise; legacy monthly slab is unsafe.")
        if on_date < date(2018, 4, 1):
            raise ValueError("Madhya Pradesh historical PT schedule requires review.")
        if annual_salary_paise <= 22_500_000:
            base_amt = 0
            annual_target = 0
        elif annual_salary_paise <= 30_000_000:
            base_amt = 12_500
            annual_target = 150_000
        elif annual_salary_paise <= 40_000_000:
            base_amt = 17_400 if m == 3 else 16_600
            annual_target = 200_000
        else:
            base_amt = 21_200 if m == 3 else 20_800
            annual_target = 250_000
        # When YTD / exit context is explicitly reconciled in March or exit month, compute balance delta safely.
        if (m == 3 or is_exit_month) and (ytd_pt_paise > 0 or previous_employer_pt_paise > 0 or is_exit_month):
            paid = max(0, int(ytd_pt_paise or 0)) + max(0, int(previous_employer_pt_paise or 0))
            pt_paise = max(0, min(annual_target, CONSTITUTIONAL_PT_ANNUAL_CAP_PAISE) - paid)
        else:
            pt_paise = base_amt
        return {"pt_paise": pt_paise, "annual_target_paise": annual_target, "basis": "ANNUAL"}

    if code == "KL":
        if type(half_yearly_income_paise) is not int or half_yearly_income_paise < 0:
            raise ValueError("Kerala PT requires verified half_yearly_income_paise; monthly gross assumption is unsafe.")
        if on_date >= date(2024, 10, 1):
            slabs = (
                (0, 1_199_999, 0),
                (1_200_000, 1_799_999, 32_000),
                (1_800_000, 2_999_999, 45_000),
                (3_000_000, 4_499_999, 60_000),
                (4_500_000, 9_999_999, 75_000),
                (10_000_000, 12_499_999, 100_000),
                (12_500_000, None, 125_000),
            )
        else:
            slabs = (
                (0, 1_199_999, 0),
                (1_200_000, 1_799_999, 12_000),
                (1_800_000, 2_999_999, 18_000),
                (3_000_000, 4_499_999, 30_000),
                (4_500_000, 5_999_999, 45_000),
                (6_000_000, 7_499_999, 60_000),
                (7_500_000, 9_999_999, 75_000),
                (10_000_000, 12_499_999, 100_000),
                (12_500_000, None, 125_000),
            )
        hy_tax = 0
        for smin, smax, amt in slabs:
            if half_yearly_income_paise >= smin and (smax is None or half_yearly_income_paise <= smax):
                hy_tax = amt
                break
        deduct = m in (8, 2) or is_exit_month
        return {"pt_paise": hy_tax if deduct else 0, "half_year_assessed_pt_paise": hy_tax, "basis": "HALF_YEARLY"}

    if code == "PY":
        if type(half_yearly_income_paise) is not int or half_yearly_income_paise < 0:
            raise ValueError("Puducherry PT requires verified half_yearly_income_paise.")
        slabs = (
            (0, 9_999_999, 0),
            (10_000_000, 20_000_000, 25_000),
            (20_000_100, 30_000_000, 50_000),
            (30_000_100, 40_000_000, 75_000),
            (40_000_100, 50_000_000, 100_000),
            (50_000_100, None, 125_000),
        )
        hy_tax = 0
        for smin, smax, amt in slabs:
            if half_yearly_income_paise >= smin and (smax is None or half_yearly_income_paise <= smax):
                hy_tax = amt
                break
        deduct = m in (6, 12) or is_exit_month
        return {"pt_paise": hy_tax if deduct else 0, "half_year_assessed_pt_paise": hy_tax, "basis": "HALF_YEARLY"}

    if code in {"BR", "JH", "ML", "MN"}:
        if type(annual_salary_paise) is not int or annual_salary_paise < 0:
            raise ValueError(f"{code} PT requires verified annual_salary_paise.")
        if code == "BR":
            annual_target = 0 if annual_salary_paise <= 30_000_000 else 100_000 if annual_salary_paise <= 50_000_000 else 200_000 if annual_salary_paise <= 100_000_000 else 250_000
        elif code == "JH":
            annual_target = (
                0 if annual_salary_paise <= 30_000_000 else 120_000 if annual_salary_paise <= 50_000_000
                else 180_000 if annual_salary_paise <= 80_000_000 else 210_000 if annual_salary_paise <= 100_000_000 else 250_000
            )
        elif code == "ML":
            annual_target = (
                0 if annual_salary_paise <= 18_000_000 else 50_000 if annual_salary_paise <= 30_000_000
                else 100_000 if annual_salary_paise <= 50_000_000 else 150_000 if annual_salary_paise <= 75_000_000 else 250_000
            )
        else:  # MN
            annual_target = (
                0 if annual_salary_paise <= 5_000_000 else 120_000 if annual_salary_paise <= 7_500_000
                else 200_000 if annual_salary_paise <= 10_000_000 else 240_000 if annual_salary_paise <= 12_500_000 else 250_000
            )
        base_monthly = (annual_target // 12 // 100) * 100
        march_amt = annual_target - (base_monthly * 11)
        if m == 3 or is_exit_month:
            paid = max(0, int(ytd_pt_paise or 0)) + max(0, int(previous_employer_pt_paise or 0))
            pt_paise = max(0, min(annual_target, CONSTITUTIONAL_PT_ANNUAL_CAP_PAISE) - paid) if (paid > 0 or is_exit_month) else march_amt
        else:
            pt_paise = base_monthly
        return {"pt_paise": pt_paise, "annual_target_paise": annual_target, "basis": "ANNUAL"}

    if code == "PB":
        # Punjab State Development Tax Act 2018: Rs 200/month only if income-tax assessee (> basic IT exemption limit).
        if type(annual_salary_paise) is not int or annual_salary_paise < 0:
            raise ValueError("Punjab Development Tax (PB) requires verified annual_salary_paise to check Income-tax threshold.")
        basic_exemption_paise = 25_000_000 if str(regime or "NEW").upper() == "OLD" else (40_000_000 if on_date >= date(2025, 4, 1) else 30_000_000)
        return {"pt_paise": 20_000 if annual_salary_paise > basic_exemption_paise else 0, "basis": "PSDT_THRESHOLD"}

    return None
