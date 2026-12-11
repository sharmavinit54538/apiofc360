"""Intelligent input normalization, ambiguity detection, and organization grounding for JD generation."""

from __future__ import annotations

import difflib
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.llm.response_parser.security import SecurityMixin
from app.models.company import Company
from app.schemas.recruitment import JobDescriptionStructuredRequest
from app.services.jd_skills_intelligence import (
    CANONICAL_SKILL_MAP,
    normalize_skill,
    normalize_skill_list,
)

CANONICAL_TITLE_EXACT: dict[str, str] = {
    "forented dev": "Frontend Developer",
    "forented developer": "Frontend Developer",
    "forentend dev": "Frontend Developer",
    "forentend developer": "Frontend Developer",
    "fronted dev": "Frontend Developer",
    "fronted developer": "Frontend Developer",
    "front end dev": "Frontend Developer",
    "front-end dev": "Frontend Developer",
    "front end developer": "Frontend Developer",
    "front-end developer": "Frontend Developer",
    "frontend dev": "Frontend Developer",
    "frontend eng": "Frontend Engineer",
    "fe dev": "Frontend Developer",
    "backed dev": "Backend Developer",
    "backed developer": "Backend Developer",
    "backnd dev": "Backend Developer",
    "back end dev": "Backend Developer",
    "back-end dev": "Backend Developer",
    "back end developer": "Backend Developer",
    "back-end developer": "Backend Developer",
    "backend dev": "Backend Developer",
    "backened dev": "Backend Developer",
    "backened developer": "Backend Developer",
    "backend eng": "Backend Engineer",
    "be dev": "Backend Developer",
    "react devloper": "React Developer",
    "react dev": "React Developer",
    "fullstak dev": "Full Stack Developer",
    "fullstak developer": "Full Stack Developer",
    "full stack dev": "Full Stack Developer",
    "fullstack dev": "Full Stack Developer",
    "fullstack developer": "Full Stack Developer",
    "full-stack dev": "Full Stack Developer",
    "full-stack developer": "Full Stack Developer",
    "qa eng": "QA Engineer",
    "q.a. eng": "QA Engineer",
    "qa engineer": "QA Engineer",
    "quality assurance eng": "QA Engineer",
    "soft eng": "Software Engineer",
    "softwrae eng": "Software Engineer",
    "sofware engineer": "Software Engineer",
    "software eng": "Software Engineer",
    "software dev": "Software Developer",
    "sde": "Software Development Engineer",
    "swe": "Software Engineer",
    "devops eng": "DevOps Engineer",
    "dev ops eng": "DevOps Engineer",
    "dev ops engineer": "DevOps Engineer",
    "ai eng": "AI Engineer",
    "ml eng": "Machine Learning Engineer",
    "ui ux designer": "UI/UX Designer",
    "ui/ux": "UI/UX Designer",
    "pm": "Product Manager",
    "ba": "Business Analyst",
    "hr exec": "HR Executive",
    "hr mgr": "HR Manager",
    "hr manajor": "HR Manager",
    "hr manger": "HR Manager",
    "hr manager": "HR Manager",
    "hr executive": "HR Executive",
    "tech recruiter": "Technical Recruiter",
    "data sci": "Data Scientist",
    "data analyst": "Data Analyst",
    "accountnt": "Accountant",
    "chartered accountnt": "Chartered Accountant",
    "sales exec": "Sales Executive",
    "mktg executive": "Marketing Executive",
    "marketing exec": "Marketing Executive",
    "cs exec": "Customer Support Executive",
    "tech support": "Technical Support Engineer",
    "ops manager": "Operations Manager",
    "cto": "Chief Technology Officer",
    "ceo": "Chief Executive Officer",
    "cfo": "Chief Financial Officer",
    "coo": "Chief Operating Officer",
    "ciso": "Chief Information Security Officer",
    "chro": "Chief Human Resources Officer",
}

_TOKEN_TYPO_MAP: dict[str, str] = {
    "forented": "Frontend",
    "forentend": "Frontend",
    "fronted": "Frontend",
    "frontned": "Frontend",
    "front-end": "Frontend",
    "backed": "Backend",
    "backened": "Backend",
    "backnd": "Backend",
    "back-end": "Backend",
    "fullstak": "Full Stack",
    "fullstack": "Full Stack",
    "full-stack": "Full Stack",
    "devloper": "Developer",
    "develper": "Developer",
    "developr": "Developer",
    "enginer": "Engineer",
    "enginerr": "Engineer",
    "eng": "Engineer",
    "dev": "Developer",
    "mangr": "Manager",
    "manger": "Manager",
    "manajor": "Manager",
    "managr": "Manager",
    "mgr": "Manager",
    "exec": "Executive",
    "exective": "Executive",
    "execitive": "Executive",
    "executve": "Executive",
    "analist": "Analyst",
    "anaylst": "Analyst",
    "accountnt": "Accountant",
    "acountant": "Accountant",
    "chartred": "Chartered",
    "desiner": "Designer",
    "recruter": "Recruiter",
    "recriuter": "Recruiter",
    "cyberscurity": "Cybersecurity",
    "warehose": "Warehouse",
    "manufactring": "Manufacturing",
    "marketng": "Marketing",
    "opertions": "Operations",
    "payrol": "Payroll",
    "teachr": "Teacher",
    "nurs": "Nurse",
    "doctr": "Doctor",
    "sr": "Senior",
    "sr.": "Senior",
    "jr": "Junior",
    "jr.": "Junior",
    "qa": "QA",
    "ui/ux": "UI/UX",
    "devops": "DevOps",
    "ai": "AI",
    "ml": "ML",
    "ai/ml": "AI/ML",
    "hr": "HR",
    "it": "IT",
    "cto": "CTO",
    "ceo": "CEO",
    "cfo": "CFO",
    "coo": "COO",
    "ciso": "CISO",
    "chro": "CHRO",
}

_DOMAIN_WORDS_FOR_FUZZY = (
    "frontend",
    "backend",
    "developer",
    "engineer",
    "designer",
    "manager",
    "analyst",
    "accountant",
    "chartered",
    "executive",
    "recruiter",
    "scientist",
    "coordinator",
    "assistant",
    "specialist",
    "software",
    "automation",
    "cybersecurity",
    "marketing",
    "operations",
    "warehouse",
    "manufacturing",
    "consultant",
    "architect",
    "administrator",
)

_AMBIGUOUS_BROAD_TITLES: dict[str, list[str]] = {
    "dev": ["Frontend Developer", "Backend Developer", "Full Stack Developer", "Software Engineer"],
    "developer": ["Frontend Developer", "Backend Developer", "Full Stack Developer", "Mobile Developer"],
    "engineer": ["Software Engineer", "QA Engineer", "DevOps Engineer", "Mechanical Engineer"],
    "manager": ["Operations Manager", "Project Manager", "Product Manager", "HR Manager"],
    "executive": ["HR Executive", "Sales Executive", "Marketing Executive", "Finance Executive"],
    "analyst": ["Business Analyst", "Data Analyst", "Financial Analyst"],
    "associate": ["Operations Associate", "HR Associate", "Sales Associate"],
    "consultant": ["HR Consultant", "Business Consultant", "IT Consultant"],
}

CANONICAL_CITY_MAP: dict[str, str] = {
    "hydrababd": "Hyderabad",
    "hydrabad": "Hyderabad",
    "hyderbad": "Hyderabad",
    "hyderabad": "Hyderabad",
    "hyd": "Hyderabad",
    "banglore": "Bengaluru",
    "benglore": "Bengaluru",
    "bangaluru": "Bengaluru",
    "bengalore": "Bengaluru",
    "bangalore": "Bengaluru",
    "bengaluru": "Bengaluru",
    "blr": "Bengaluru",
    "mumbay": "Mumbai",
    "bomaby": "Mumbai",
    "mumbai": "Mumbai",
    "dehli": "Delhi",
    "delhi": "Delhi",
    "new dehli": "New Delhi",
    "new delhi": "New Delhi",
    "ncr": "NCR",
    "delhi ncr": "Delhi NCR",
    "gurgoan": "Gurugram",
    "gurgaon": "Gurugram",
    "gurugram": "Gurugram",
    "puna": "Pune",
    "pune": "Pune",
    "chenai": "Chennai",
    "chennai": "Chennai",
    "kolkatta": "Kolkata",
    "kolkata": "Kolkata",
    "ahmedabd": "Ahmedabad",
    "ahmdabad": "Ahmedabad",
    "ahmedabad": "Ahmedabad",
    "noida": "Noida",
    "kochi": "Kochi",
    "cochin": "Kochi",
    "chandigarh": "Chandigarh",
    "jaipur": "Jaipur",
    "indore": "Indore",
    "remote": "Remote",
}

_PRESERVED_UPPER_TOKENS = {"NCR", "USA", "US", "UK", "UAE", "EU", "CA", "NY", "TX", "APAC", "EMEA"}

@dataclass
class NormalizationResult:
    """Normalized request fields along with transparent audit changes & ambiguity warnings."""

    job_title: str
    location: str
    work_mode: str
    skills: list[str]
    department: str
    experience_min: float
    experience_max: float | None
    experience_tier: str
    fresher_eligible: bool
    seniority_level: str = "Mid-Level"
    role_domain: str | None = None
    normalization_changes: list[dict[str, Any]] = field(default_factory=list)
    validation_warnings: list[str] = field(default_factory=list)
    suggested_corrections: list[dict[str, Any]] = field(default_factory=list)


def normalize_job_title(
    raw_title: str,
    department: str = "",
    category: str | None = None,
) -> tuple[str, list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    """Normalize obvious spelling/abbreviation mistakes while preserving custom titles and flagging ambiguity."""
    clean = re.sub(r"\s+", " ", SecurityMixin.sanitize_user_input(raw_title or "", max_length=200)).strip()
    changes: list[dict[str, Any]] = []
    warnings: list[str] = []
    suggestions: list[dict[str, Any]] = []

    if not clean:
        return "", changes, warnings, suggestions

    lower = clean.lower()

    # 1. Ambiguous single-word generic title without specialization (don't guess!)
    if lower in _AMBIGUOUS_BROAD_TITLES and not department.strip() and not (category or "").strip():
        normalized = clean.title()
        opts = _AMBIGUOUS_BROAD_TITLES[lower]
        warnings.append(
            f"Job title '{clean}' is broad and may be ambiguous. Consider specifying specialization (e.g. {', '.join(opts[:3])})."
        )
        suggestions.append({
            "field": "job_title",
            "original": clean,
            "suggestions": opts,
            "reason": "Broad role title; specify specialization for higher-accuracy JD generation.",
        })
        return normalized, changes, warnings, suggestions

    # 2. Exact canonical role typo / shorthand match
    if lower in CANONICAL_TITLE_EXACT:
        norm = CANONICAL_TITLE_EXACT[lower]
        if norm != clean:
            changes.append({
                "field": "job_title",
                "original": clean,
                "normalized": norm,
                "reason": "Corrected spelling/abbreviation in job title.",
            })
        return norm, changes, warnings, suggestions

    # 3. Token-wise correction for composite titles (e.g., "Senior Forented Dev" -> "Senior Frontend Developer")
    raw_tokens = clean.split(" ")
    fixed_tokens: list[str] = []
    changed_any = False

    for idx, tok in enumerate(raw_tokens):
        tok_low = tok.lower()
        if tok_low in _TOKEN_TYPO_MAP:
            mapped = _TOKEN_TYPO_MAP[tok_low]
            # Keep standalone 'dev' or 'eng' unless preceded/followed by domain context
            if tok_low in {"dev", "eng", "exec", "mgr"} and len(raw_tokens) == 1:
                fixed_tokens.append(tok)
            else:
                if mapped != tok:
                    changed_any = True
                fixed_tokens.append(mapped)
            continue

        # Conservative fuzzy match (>= 0.84) only on longer alphabetic words
        if len(tok_low) >= 6 and tok_low.isalpha():
            matches = difflib.get_close_matches(tok_low, _DOMAIN_WORDS_FOR_FUZZY, n=1, cutoff=0.84)
            if matches and matches[0] != tok_low:
                changed_any = True
                fixed_tokens.append(matches[0].capitalize())
                continue

        # Fix lowercase normal words while preserving intentional casing
        fixed_tokens.append(tok.capitalize() if tok.islower() else tok)

    candidate = re.sub(r"\s+", " ", " ".join(fixed_tokens)).strip()
    candidate_low = candidate.lower()
    if candidate_low in CANONICAL_TITLE_EXACT:
        candidate = CANONICAL_TITLE_EXACT[candidate_low]
        changed_any = candidate != clean

    if candidate != clean and (changed_any or clean.islower()):
        changes.append({
            "field": "job_title",
            "original": clean,
            "normalized": candidate,
            "reason": "Corrected spelling or capitalization in job title.",
        })
        return candidate, changes, warnings, suggestions

    return clean, changes, warnings, suggestions


def normalize_location(raw_location: str) -> tuple[str, list[dict[str, Any]]]:
    """Normalize obvious city spelling & capitalization mistakes while preserving valid locations."""
    clean = re.sub(r"\s+", " ", SecurityMixin.sanitize_user_input(raw_location or "", max_length=150)).strip()
    if not clean:
        return "On-site", []

    lower_full = clean.lower()
    if lower_full in CANONICAL_CITY_MAP:
        norm = CANONICAL_CITY_MAP[lower_full]
        changes = (
            [{
                "field": "location",
                "original": clean,
                "normalized": norm,
                "reason": "Corrected city spelling and capitalization.",
            }]
            if norm != clean
            else []
        )
        return norm, changes

    parts = [p.strip() for p in clean.split(",") if p.strip()]
    norm_parts: list[str] = []
    for part in parts:
        p_low = part.lower()
        if p_low in CANONICAL_CITY_MAP:
            norm_parts.append(CANONICAL_CITY_MAP[p_low])
            continue
        words = []
        for w in part.split(" "):
            w_low = w.lower()
            if w.upper() in _PRESERVED_UPPER_TOKENS:
                words.append(w.upper())
            elif w_low in CANONICAL_CITY_MAP:
                words.append(CANONICAL_CITY_MAP[w_low])
            elif len(w_low) >= 5 and w_low.isalpha():
                matches = difflib.get_close_matches(w_low, list(CANONICAL_CITY_MAP.keys()), n=1, cutoff=0.84)
                if matches:
                    words.append(CANONICAL_CITY_MAP[matches[0]])
                else:
                    words.append(w.capitalize() if w.islower() else w)
            else:
                words.append(w.capitalize() if w.islower() else w)
        norm_parts.append(" ".join(words))

    normalized = ", ".join(norm_parts)
    changes = []
    if normalized != clean:
        changes.append({
            "field": "location",
            "original": clean,
            "normalized": normalized,
            "reason": "Corrected spelling or formatting in job location.",
        })
    return normalized, changes


def normalize_work_mode(raw_work_mode: str | None) -> str:
    low = (raw_work_mode or "On-site").strip().lower()
    if low in {"on-site", "onsite", "on site", "on_site", "in-office", "in office", "office"}:
        return "On-site"
    if low in {"remote", "wfh", "work from home"}:
        return "Remote"
    if low == "hybrid":
        return "Hybrid"
    if low in {"field-based", "field based", "field_based", "field"}:
        return "Field-based"
    return "On-site"


_DOMAIN_KEYWORDS: dict[str, tuple[str, ...]] = {
    "cybersecurity": (
        "cybersecurity",
        "cyber security",
        "information security",
        "infosec",
        "soc analyst",
        "penetration tester",
        "security analyst",
        "security engineer",
        "ciso",
    ),
    "ai_data": (
        "artificial intelligence",
        "machine learning",
        "deep learning",
        "data science",
        "data scientist",
        "data analytics",
        "data analyst",
        "data engineer",
        "business intelligence",
        "ai/ml",
        "ai engineer",
        "ml engineer",
        "nlp",
        "llm",
        "analytics",
    ),
    "human_resources": (
        "human resources",
        "human resource",
        "technical recruiter",
        "talent acquisition",
        "people ops",
        "people operations",
        "hr executive",
        "hr manager",
        "chro",
        "recruiting",
        "recruitment",
        "recruiter",
        "hr",
        "l&d",
    ),
    "support": (
        "customer support",
        "customer service",
        "customer success",
        "technical support",
        "support executive",
        "service desk",
        "helpdesk",
    ),
    "healthcare": (
        "healthcare",
        "registered nurse",
        "staff nurse",
        "nurse",
        "doctor",
        "physician",
        "clinical",
        "pharmacist",
        "medical",
        "hospital",
        "nursing",
    ),
    "manufacturing": (
        "manufacturing",
        "manufacturing engineer",
        "production engineer",
        "plant manager",
        "industrial engineer",
        "cnc",
        "assembly",
        "production",
        "mechanical",
    ),
    "logistics": (
        "logistics",
        "warehouse manager",
        "warehouse",
        "supply chain",
        "inventory",
        "freight",
        "fleet",
        "dispatch",
        "procurement",
    ),
    "education": (
        "education",
        "teacher",
        "lecturer",
        "professor",
        "instructor",
        "academic",
        "curriculum",
        "trainer",
        "faculty",
    ),
    "retail": (
        "retail",
        "store manager",
        "merchandiser",
        "visual merchandising",
        "cashier",
        "e-commerce",
        "ecommerce",
    ),
    "administration": (
        "administration",
        "office manager",
        "executive assistant",
        "administrative",
        "receptionist",
        "front desk",
        "admin",
    ),
    "legal": (
        "legal",
        "general counsel",
        "corporate counsel",
        "attorney",
        "lawyer",
        "paralegal",
        "compliance",
        "regulatory",
    ),
    "finance": (
        "finance",
        "chartered accountant",
        "accounting",
        "accountant",
        "accounts",
        "payroll",
        "auditor",
        "audit",
        "taxation",
        "tax",
        "treasury",
        "fp&a",
        "cfo",
    ),
    "sales": (
        "sales",
        "business development",
        "account executive",
        "account manager",
        "revenue",
        "partnerships",
    ),
    "marketing": (
        "marketing",
        "digital marketing",
        "growth",
        "brand",
        "seo",
        "sem",
        "public relations",
        "communications",
    ),
    "design": (
        "ui/ux",
        "graphic designer",
        "product designer",
        "ux",
        "ui",
        "design",
        "creative",
        "graphic",
    ),
    "operations": (
        "operations",
        "facilities",
        "coo",
    ),
    "engineering": (
        "software engineering",
        "information technology",
        "software",
        "frontend",
        "backend",
        "full stack",
        "fullstack",
        "devops",
        "developer",
        "programmer",
        "sde",
        "swe",
        "qa",
        "quality assurance",
        "platform",
        "infrastructure",
        "cto",
        "engineering",
        "technology",
        "tech",
        "it",
    ),
    "executive": (
        "executive management",
        "chief executive officer",
        "managing director",
        "vice president",
        "ceo",
        "vp",
    ),
}

_DOMAIN_DISPLAY_NAMES: dict[str, str] = {
    "engineering": "Engineering",
    "cybersecurity": "Cybersecurity",
    "ai_data": "AI & Data Science",
    "human_resources": "Human Resources",
    "finance": "Finance & Accounting",
    "sales": "Sales",
    "marketing": "Marketing",
    "design": "Design",
    "healthcare": "Healthcare",
    "manufacturing": "Manufacturing",
    "legal": "Legal",
    "operations": "Operations",
    "administration": "Administration",
    "support": "Customer Support",
    "logistics": "Logistics",
    "education": "Education",
    "retail": "Retail",
    "executive": "Executive Management",
}

_COMPATIBLE_DOMAIN_PAIRS: set[frozenset[str]] = {
    frozenset({"engineering", "ai_data"}),
    frozenset({"engineering", "cybersecurity"}),
    frozenset({"engineering", "support"}),
    frozenset({"engineering", "design"}),
    frozenset({"engineering", "executive"}),
    frozenset({"operations", "logistics"}),
    frozenset({"operations", "manufacturing"}),
    frozenset({"operations", "administration"}),
    frozenset({"operations", "retail"}),
    frozenset({"sales", "marketing"}),
    frozenset({"sales", "retail"}),
    frozenset({"finance", "legal"}),
    frozenset({"executive", "finance"}),
    frozenset({"executive", "operations"}),
    frozenset({"executive", "human_resources"}),
    frozenset({"executive", "sales"}),
    frozenset({"executive", "marketing"}),
}


def _classify_functional_domain(text: str | None) -> str | None:
    """Classify a category, department, or title string into a canonical functional domain."""
    clean = re.sub(r"[^a-z0-9/&+\s-]", " ", (text or "").lower()).strip()
    if not clean:
        return None
    # Match longest/most specific phrases first across all domains
    ranked_pairs: list[tuple[int, str, str]] = []
    for domain, keywords in _DOMAIN_KEYWORDS.items():
        for kw in keywords:
            ranked_pairs.append((len(kw), domain, kw))
    ranked_pairs.sort(key=lambda x: x[0], reverse=True)
    for _, domain, kw in ranked_pairs:
        if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", clean):
            return domain
    return None


def _domains_compatible(d1: str, d2: str, *, title_clean: str = "", category_clean: str = "", dept_clean: str = "") -> bool:
    if d1 == d2:
        return True
    if frozenset({d1, d2}) in _COMPATIBLE_DOMAIN_PAIRS:
        return True
    combined = f"{title_clean} {category_clean} {dept_clean}".lower()
    # Cross-functional exceptions supported in real enterprises
    if "payroll" in combined and {d1, d2} == {"human_resources", "finance"}:
        return True
    if "business analyst" in combined and d1 in {"ai_data", "finance", "operations", "engineering"} and d2 in {"ai_data", "finance", "operations", "engineering"}:
        return True
    if "product manager" in combined and d1 in {"engineering", "design", "operations", "marketing", "executive"} and d2 in {"engineering", "design", "operations", "marketing", "executive"}:
        return True
    if "manufacturing engineer" in combined and {d1, d2} == {"manufacturing", "engineering"}:
        return True
    return False


def detect_category_department_mismatch(
    category: str | None,
    department: str | None,
    job_title: str | None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Flag category/department/role domain inconsistencies without mutating user selections."""
    warnings: list[str] = []
    suggestions: list[dict[str, Any]] = []

    cat_clean = (category or "").strip()
    dept_clean = (department or "").strip()
    title_clean = (job_title or "").strip()

    cat_domain = _classify_functional_domain(cat_clean)
    dept_domain = _classify_functional_domain(dept_clean)
    title_domain = _classify_functional_domain(title_clean)

    if (
        cat_clean
        and dept_clean
        and cat_domain
        and dept_domain
        and not _domains_compatible(cat_domain, dept_domain, title_clean=title_clean, category_clean=cat_clean, dept_clean=dept_clean)
    ):
        suggested_dept = _DOMAIN_DISPLAY_NAMES.get(cat_domain, cat_clean)
        warnings.append(
            f"Category '{cat_clean}' and department '{dept_clean}' belong to different functional domains; "
            "user-selected values were preserved—please verify before publishing."
        )
        suggestions.append({
            "field": "department",
            "original": dept_clean,
            "suggestions": [suggested_dept],
            "reason": f"Department '{dept_clean}' appears inconsistent with category '{cat_clean}'.",
        })
    elif (
        dept_clean
        and title_clean
        and dept_domain
        and title_domain
        and not _domains_compatible(title_domain, dept_domain, title_clean=title_clean, category_clean=cat_clean, dept_clean=dept_clean)
    ):
        # Avoid double-warning when category already flagged mismatch against department
        suggested_dept = _DOMAIN_DISPLAY_NAMES.get(title_domain, title_clean)
        warnings.append(
            f"Job title '{title_clean}' and department '{dept_clean}' appear to belong to different functional domains; "
            "user-selected values were preserved."
        )
        suggestions.append({
            "field": "department",
            "original": dept_clean,
            "suggestions": [suggested_dept],
            "reason": f"Department '{dept_clean}' may not align with role '{title_clean}'.",
        })

    return warnings, suggestions


_TITLE_SENIORITY_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:ceo|cto|cfo|coo|ciso|chro|chief\s+\w+\s+officer)\b", re.I), "C-Level"),
    (re.compile(r"\b(?:vp|vice\s+president|executive\s+director|managing\s+director|svp|evp)\b", re.I), "Executive"),
    (re.compile(r"\bdirector\b", re.I), "Director"),
    (re.compile(r"\bsenior\s+manager\b", re.I), "Senior Manager"),
    (re.compile(r"\bmanager\b", re.I), "Manager"),
    (re.compile(r"\b(?:lead|principal|staff|architect)\b", re.I), "Lead"),
    (re.compile(r"\b(?:senior|sr\.?)\b", re.I), "Senior"),
    (re.compile(r"\bintern(?:ship)?\b", re.I), "Intern"),
    (re.compile(r"\b(?:fresher|trainee|graduate\s+engineer)\b", re.I), "Fresher"),
    (re.compile(r"\b(?:junior|jr\.?)\b", re.I), "Junior"),
    (re.compile(r"\bassociate\b", re.I), "Associate"),
)

_CANONICAL_SENIORITY_MAP: dict[str, str] = {
    "intern": "Intern",
    "fresher": "Fresher",
    "entry-level": "Fresher",
    "entry level": "Fresher",
    "junior": "Junior",
    "associate": "Associate",
    "mid-level": "Mid-Level",
    "mid level": "Mid-Level",
    "mid": "Mid-Level",
    "experienced": "Mid-Level",
    "senior": "Senior",
    "lead": "Lead",
    "principal": "Lead",
    "staff": "Lead",
    "manager": "Manager",
    "senior manager": "Senior Manager",
    "director": "Director",
    "executive": "Executive",
    "c-level": "C-Level",
    "c level": "C-Level",
}


def determine_seniority_level(
    job_title: str,
    experience_min: float,
    experience_max: float | None,
    explicit_seniority: str | None = None,
    explicit_exp_level: str | None = None,
) -> tuple[str, str | None]:
    """Determine canonical seniority across 12 tiers and detect title/experience inconsistencies."""
    title_seniority: str | None = None
    for pat, label in _TITLE_SENIORITY_RULES:
        if pat.search(job_title or ""):
            title_seniority = label
            break

    explicit_raw = (explicit_seniority or explicit_exp_level or "").strip().lower()
    explicit_norm = _CANONICAL_SENIORITY_MAP.get(explicit_raw)

    resolved = explicit_norm or title_seniority
    if not resolved:
        upper = float(experience_max) if experience_max is not None else float(experience_min)
        if float(experience_min) == 0.0 and upper <= 1.0:
            resolved = "Fresher"
        elif upper <= 2.5:
            resolved = "Junior"
        elif upper <= 5.0:
            resolved = "Mid-Level"
        elif upper <= 8.0:
            resolved = "Senior"
        else:
            resolved = "Lead"

    # Check title vs experience consistency
    conflict_warning: str | None = None
    if title_seniority in {"Senior", "Lead", "Senior Manager", "Director", "Executive", "C-Level"}:
        if float(experience_min) == 0.0 and (experience_max is None or float(experience_max) <= 1.0) and (
            explicit_raw in {"", "fresher", "intern", "entry-level"} or experience_max is not None
        ):
            conflict_warning = (
                f"Job title '{job_title}' implies {title_seniority}-level seniority, which contrasts with "
                f"{int(experience_min) if float(experience_min).is_integer() else experience_min}"
                f"{f'–{int(experience_max) if float(experience_max).is_integer() else experience_max}' if experience_max is not None else '+'} years experience; "
                "user-selected values were preserved."
            )
    elif title_seniority in {"Intern", "Fresher"} and float(experience_min) >= 3.0:
        conflict_warning = (
            f"Job title '{job_title}' implies {title_seniority}-level eligibility, which contrasts with "
            f"minimum {experience_min} years experience; user-selected values were preserved."
        )

    return resolved, conflict_warning


def determine_experience_tier(min_years: float, max_years: float | None) -> tuple[str, bool]:
    """Classify seniority/experience expectations accurately across 0-1, 1-3, 3-5, 5-8, 8+, and mixed ranges."""
    fresher_eligible = float(min_years) == 0.0
    upper = float(max_years) if max_years is not None else float(min_years)

    if fresher_eligible and upper <= 1.0:
        return "0-1", True
    if fresher_eligible and upper <= 4.5:
        return "0-4", True
    if upper <= 3.0:
        return "1-3", fresher_eligible
    if upper <= 5.0:
        return "3-5", fresher_eligible
    if upper <= 8.0:
        return "5-8", fresher_eligible
    return "8+", fresher_eligible


def normalize_jd_inputs(payload: JobDescriptionStructuredRequest) -> NormalizationResult:
    """Normalize title, skills, location, work mode, and classify experience tier without discarding recruiter rules."""
    changes: list[dict[str, Any]] = []
    warnings: list[str] = []
    suggestions: list[dict[str, Any]] = []

    work_mode = normalize_work_mode(payload.work_mode)
    dept = re.sub(r"\s+", " ", SecurityMixin.sanitize_user_input(payload.department or "", max_length=120)).strip()
    category = re.sub(r"\s+", " ", SecurityMixin.sanitize_user_input(payload.category or "", max_length=100)).strip()

    norm_title, title_changes, title_warnings, title_suggestions = normalize_job_title(
        payload.job_title,
        department=dept,
        category=category or None,
    )
    norm_loc, loc_changes = normalize_location(payload.location)
    norm_skills, skill_changes, skill_warnings = normalize_skill_list(payload.skills)

    # Respect opt-out of auto normalization if caller requested suggestions only
    auto_apply = getattr(payload, "auto_apply_normalizations", True)
    final_title = norm_title if auto_apply else payload.job_title.strip()
    final_loc = norm_loc if auto_apply else payload.location.strip()
    # Required skills must remain atomic and deduplicated even when title/location
    # spelling auto-correction is disabled.
    final_skills = norm_skills

    changes.extend(title_changes)
    changes.extend(loc_changes)
    changes.extend(skill_changes)
    warnings.extend(title_warnings)
    warnings.extend(skill_warnings)
    suggestions.extend(title_suggestions)

    mismatch_warnings, mismatch_suggestions = detect_category_department_mismatch(
        category=category or None,
        department=dept,
        job_title=final_title,
    )
    warnings.extend(mismatch_warnings)
    suggestions.extend(mismatch_suggestions)

    exp_tier, fresher_eligible = determine_experience_tier(payload.experience_min, payload.experience_max)
    seniority_level, title_exp_conflict = determine_seniority_level(
        final_title,
        payload.experience_min,
        payload.experience_max,
        explicit_seniority=payload.seniority_level,
        explicit_exp_level=payload.experience_level,
    )
    role_domain = _classify_functional_domain(final_title) or _classify_functional_domain(category or dept)

    exp_lvl_low = (payload.experience_level or "").strip().lower()
    if exp_lvl_low == "fresher" and float(payload.experience_min) >= 3.0:
        warnings.append(
            f"experience_level '{payload.experience_level}' contrasts with experience_min={payload.experience_min}; "
            "user-selected values were preserved."
        )
    elif exp_lvl_low in {"senior", "lead", "principal", "staff"} and float(payload.experience_min) == 0.0 and (
        payload.experience_max is not None and float(payload.experience_max) <= 1.0
    ):
        warnings.append(
            f"experience_level '{payload.experience_level}' contrasts with 0–{payload.experience_max} years experience; "
            "user-selected values were preserved."
        )
    elif title_exp_conflict:
        warnings.append(title_exp_conflict)

    # Salary frequency check: never invent or assume missing frequency
    if (
        getattr(payload, "include_salary", True)
        and (payload.salary_min is not None or payload.salary_max is not None)
        and not getattr(payload, "salary_period", None)
    ):
        warnings.append(
            "Salary payment frequency (Hourly, Daily, Weekly, Monthly, or Annual CTC) was not specified; "
            "please clarify before publishing."
        )

    # Ambiguous location/work-mode check
    if work_mode == "Remote" and loc_changes == [] and norm_loc.lower() == "on-site":
        norm_loc = "Remote"
        final_loc = "Remote"

    return NormalizationResult(
        job_title=final_title,
        location=final_loc,
        work_mode=work_mode,
        skills=final_skills,
        department=dept,
        experience_min=float(payload.experience_min),
        experience_max=float(payload.experience_max) if payload.experience_max is not None else None,
        experience_tier=exp_tier,
        fresher_eligible=fresher_eligible,
        seniority_level=seniority_level,
        role_domain=role_domain,
        normalization_changes=changes,
        validation_warnings=warnings,
        suggested_corrections=suggestions,
    )


def _extract_string_list(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        return [line.lstrip("- ").strip() for line in re.split(r"[\r\n,]+", raw) if line.strip()]
    return []


async def extract_authorized_company_context(
    db: AsyncSession,
    claims: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Safely extract ONLY authorized organization profile and approved benefit/policy metadata for the caller's tenant."""
    if not isinstance(claims, dict):
        return None
    co_id_raw = claims.get("company_id")
    if not co_id_raw:
        return None

    try:
        company_uuid = uuid.UUID(str(co_id_raw))
    except (ValueError, TypeError):
        return None

    res = await db.execute(select(Company).where(Company.id == company_uuid))
    comp = res.scalar_one_or_none()
    if not comp:
        return None

    prof = comp.company_profile if isinstance(comp.company_profile, dict) else {}
    hr_cfg = comp.hr_settings if isinstance(comp.hr_settings, dict) else {}

    company_name = (comp.brand_display_name or comp.name or "").strip()
    description = (
        prof.get("description")
        or prof.get("about")
        or prof.get("company_overview")
        or prof.get("summary")
        or ""
    )
    culture = prof.get("culture") or prof.get("company_culture") or ""
    industry = str(prof.get("industry") or "").strip()
    website = str(prof.get("website") or "").strip()
    mission = str(prof.get("mission") or prof.get("company_mission") or prof.get("vision") or "").strip()
    products_and_services = _extract_string_list(
        prof.get("products_and_services") or prof.get("products") or prof.get("services") or prof.get("offerings")
    )

    # Office locations strictly from verified company data (OfficeLocation, Branch, CompanyProfile)
    from app.attendance.models.office_location import OfficeLocation
    from app.models.company import Branch

    locations: list[str] = []
    office_rows = (
        await db.execute(
            select(OfficeLocation.name, OfficeLocation.branch).where(
                OfficeLocation.company_id == company_uuid,
                OfficeLocation.is_active == True,  # noqa: E712
            )
        )
    ).all()
    for name, branch in office_rows:
        loc_str = f"{name} ({branch})" if branch and branch.strip() and branch.strip().lower() not in name.lower() else name
        if loc_str and loc_str not in locations:
            locations.append(loc_str)

    branch_rows = (
        await db.execute(
            select(Branch.name).where(
                Branch.company_id == company_uuid,
                Branch.is_active == True,  # noqa: E712
            )
        )
    ).scalars().all()
    for b_name in branch_rows:
        if b_name and b_name.strip() and b_name.strip() not in locations:
            locations.append(b_name.strip())

    for loc_key in ("office_locations", "locations"):
        for item in _extract_string_list(prof.get(loc_key)):
            if item not in locations:
                locations.append(item)
    hq_parts = [str(prof.get(k) or "").strip() for k in ("city", "state", "country")]
    hq = ", ".join(p for p in hq_parts if p)
    if hq and hq not in locations:
        locations.append(hq)

    # Approved company benefits ONLY if explicitly configured in company profile or HR settings
    approved_benefits: list[str] = []
    for source_dict in (prof, hr_cfg):
        for b_key in ("approved_benefits", "benefits", "perks"):
            for item in _extract_string_list(source_dict.get(b_key)):
                if item not in approved_benefits:
                    approved_benefits.append(item)

    # Approved work / employment policies ONLY if stored in company data
    work_policies: list[str] = []
    for source_dict in (prof, hr_cfg):
        for p_key in ("work_policy", "work_policies", "employment_policy", "employment_policies"):
            val = source_dict.get(p_key)
            if isinstance(val, str) and val.strip():
                work_policies.append(val.strip())
            elif isinstance(val, dict):
                for k, v in val.items():
                    if v:
                        work_policies.append(f"{k}: {v}")
            elif isinstance(val, list):
                work_policies.extend(str(x).strip() for x in val if str(x).strip())

    approved_qualifications: list[str] = []
    for source_dict in (prof, hr_cfg):
        for q_key in ("approved_qualifications", "education_policy", "minimum_education"):
            for item in _extract_string_list(source_dict.get(q_key)):
                if item not in approved_qualifications:
                    approved_qualifications.append(item)

    career_growth_policy: list[str] = []
    for source_dict in (prof, hr_cfg):
        for g_key in ("career_growth", "career_paths", "growth_policy"):
            for item in _extract_string_list(source_dict.get(g_key)):
                if item not in career_growth_policy:
                    career_growth_policy.append(item)

    return {
        "company_id": str(comp.id),
        "name": company_name,
        "industry": industry,
        "domain": prof.get("domain"),
        "website": website or None,
        "description": str(description).strip() or None,
        "culture": str(culture).strip() or None,
        "mission": mission or None,
        "products_and_services": products_and_services,
        "office_locations": locations,
        "approved_benefits": approved_benefits,
        "work_policies": work_policies,
        "approved_qualifications": approved_qualifications,
        "career_growth_policy": career_growth_policy,
    }
