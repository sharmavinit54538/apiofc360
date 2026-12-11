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

# ---------------------------------------------------------------------------
# Canonical Mappings (Spelling, Spacing, Abbreviations, Capitalization)
# ---------------------------------------------------------------------------

CANONICAL_SKILL_MAP: dict[str, str] = {
    "react": "React.js",
    "reactjs": "React.js",
    "react.js": "React.js",
    "react js": "React.js",
    "reacjs": "React.js",
    "ts": "TypeScript",
    "typescript": "TypeScript",
    "type script": "TypeScript",
    "typscript": "TypeScript",
    "typescipt": "TypeScript",
    "js": "JavaScript",
    "javascript": "JavaScript",
    "java script": "JavaScript",
    "javscript": "JavaScript",
    "javascipt": "JavaScript",
    "python": "Python",
    "py": "Python",
    "python3": "Python",
    "phyton": "Python",
    "pyhton": "Python",
    "pythn": "Python",
    "node": "Node.js",
    "nodejs": "Node.js",
    "node.js": "Node.js",
    "node js": "Node.js",
    "fastapi": "FastAPI",
    "fast api": "FastAPI",
    "django": "Django",
    "flask": "Flask",
    "express": "Express.js",
    "expressjs": "Express.js",
    "express.js": "Express.js",
    "postgres": "PostgreSQL",
    "postgresql": "PostgreSQL",
    "postgress": "PostgreSQL",
    "postgre": "PostgreSQL",
    "postgre sql": "PostgreSQL",
    "psql": "PostgreSQL",
    "docker": "Docker",
    "doker": "Docker",
    "k8s": "Kubernetes",
    "kubernetes": "Kubernetes",
    "kubernates": "Kubernetes",
    "aws": "AWS",
    "amazon web services": "AWS",
    "gcp": "Google Cloud (GCP)",
    "google cloud": "Google Cloud (GCP)",
    "azure": "Azure",
    "microsoft azure": "Azure",
    "graphql": "GraphQL",
    "graph ql": "GraphQL",
    "rest": "REST APIs",
    "restful": "REST APIs",
    "rest api": "REST APIs",
    "rest apis": "REST APIs",
    "rest api integration": "REST API Integration",
    "git": "Git",
    "github": "GitHub",
    "gitlab": "GitLab",
    "ci/cd": "CI/CD",
    "cicd": "CI/CD",
    "ci cd": "CI/CD",
    "mongodb": "MongoDB",
    "mongo db": "MongoDB",
    "mongo": "MongoDB",
    "redis": "Redis",
    "sql": "SQL",
    "mysql": "MySQL",
    "my sql": "MySQL",
    "nosql": "NoSQL",
    "nextjs": "Next.js",
    "next.js": "Next.js",
    "next js": "Next.js",
    "next": "Next.js",
    "vue": "Vue.js",
    "vuejs": "Vue.js",
    "vue.js": "Vue.js",
    "vue js": "Vue.js",
    "angular": "Angular",
    "angularjs": "Angular",
    "c++": "C++",
    "cpp": "C++",
    "c#": "C#",
    "csharp": "C#",
    "golang": "Go",
    "go": "Go",
    "java": "Java",
    "spring": "Spring Boot",
    "springboot": "Spring Boot",
    "spring boot": "Spring Boot",
    "terraform": "Terraform",
    "kafka": "Apache Kafka",
    "spark": "Apache Spark",
    "tailwind": "Tailwind CSS",
    "tailwindcss": "Tailwind CSS",
    "tailwind css": "Tailwind CSS",
    "tilwind css": "Tailwind CSS",
    "redux": "Redux",
    "html": "HTML5",
    "html5": "HTML5",
    "html 5": "HTML5",
    "css": "CSS",
    "css3": "CSS3",
    "css 3": "CSS3",
    "sass": "SASS/SCSS",
    "scss": "SASS/SCSS",
    "jira": "Jira",
    "linux": "Linux",
    "selenium": "Selenium",
    "playwright": "Playwright",
    "cypress": "Cypress",
    "postman": "Postman",
    "api testing": "API Testing",
    "manual testing": "Manual Testing",
    "automation testing": "Automation Testing",
    "regression testing": "Regression Testing",
    "frontend testing": "Frontend Testing",
    "responsive design": "Responsive Web Design",
    "responsive web design": "Responsive Web Design",
    "figma": "Figma",
    "excel": "Microsoft Excel",
    "ms excel": "Microsoft Excel",
    "microsoft excel": "Microsoft Excel",
    "tally": "Tally ERP",
    "tally erp": "Tally ERP",
    "gst": "GST Compliance",
    "crm": "CRM",
    "seo": "SEO",
    "sem": "SEM",
    "power bi": "Power BI",
    "powerbi": "Power BI",
    "tableau": "Tableau",
    "pytorch": "PyTorch",
    "tensorflow": "TensorFlow",
    "scikit-learn": "scikit-learn",
    "sklearn": "scikit-learn",
    "llm": "LLMs",
    "llms": "LLMs",
    "rag": "RAG",
}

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
    "backend eng": "Backend Engineer",
    "be dev": "Backend Developer",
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
    "hr manager": "HR Manager",
    "hr executive": "HR Executive",
    "tech recruiter": "Technical Recruiter",
    "data sci": "Data Scientist",
    "data analyst": "Data Analyst",
    "accountnt": "Accountant",
    "sales exec": "Sales Executive",
    "mktg executive": "Marketing Executive",
    "marketing exec": "Marketing Executive",
    "cs exec": "Customer Support Executive",
    "tech support": "Technical Support Engineer",
    "ops manager": "Operations Manager",
}

_TOKEN_TYPO_MAP: dict[str, str] = {
    "forented": "Frontend",
    "forentend": "Frontend",
    "fronted": "Frontend",
    "frontned": "Frontend",
    "front-end": "Frontend",
    "backed": "Backend",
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
    "mgr": "Manager",
    "exec": "Executive",
    "exective": "Executive",
    "execitive": "Executive",
    "analist": "Analyst",
    "anaylst": "Analyst",
    "accountnt": "Accountant",
    "acountant": "Accountant",
    "desiner": "Designer",
    "recruter": "Recruiter",
    "recriuter": "Recruiter",
    "qa": "QA",
    "ui/ux": "UI/UX",
    "devops": "DevOps",
    "ai": "AI",
    "ml": "ML",
    "hr": "HR",
    "it": "IT",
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
    "executive",
    "recruiter",
    "scientist",
    "coordinator",
    "assistant",
    "specialist",
    "software",
    "automation",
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

_AMBIGUOUS_NOISE_SKILLS = {"dev", "tech", "work", "misc", "other", "na", "n/a", "none", "test"}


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
    normalization_changes: list[dict[str, Any]] = field(default_factory=list)
    validation_warnings: list[str] = field(default_factory=list)
    suggested_corrections: list[dict[str, Any]] = field(default_factory=list)


def normalize_skill(raw_skill: str) -> str:
    """Normalize a single skill token cleanly to standard capitalization/spelling."""
    s = re.sub(r"\s+", " ", (raw_skill or "").strip())
    if not s:
        return ""
    lower = s.lower()
    if lower in CANONICAL_SKILL_MAP:
        return CANONICAL_SKILL_MAP[lower]
    compact = re.sub(r"[-_\s]+", " ", lower).strip()
    if compact in CANONICAL_SKILL_MAP:
        return CANONICAL_SKILL_MAP[compact]
    # Preserve intentional mixedCase/ACRONYM spellings (e.g. FastAPI, GraphQL, AWS)
    if any(ch.isupper() for ch in s[1:]) or s.isupper():
        return s
    return " ".join(part.capitalize() if not part.isupper() else part for part in s.split(" "))


def normalize_skill_list(raw_skills: list[str]) -> tuple[list[str], list[dict[str, Any]], list[str]]:
    """Normalize & deduplicate skills while recording changes and flagging unclear entries."""
    result: list[str] = []
    seen: set[str] = set()
    changes: list[dict[str, Any]] = []
    warnings: list[str] = []

    def split_known_sequence(value: str) -> list[str]:
        """Split only when the entire string is recognizable; preserve unknown multi-word skills."""
        words = value.lower().split()
        if len(words) < 2 or value.lower() in CANONICAL_SKILL_MAP:
            return [value]
        aliases = sorted(CANONICAL_SKILL_MAP, key=lambda item: len(item.split()), reverse=True)
        parts: list[str] = []
        index = 0
        while index < len(words):
            match = next((alias for alias in aliases if words[index:index + len(alias.split())] == alias.split()), None)
            if match is None:
                return [value]
            parts.append(match)
            index += len(match.split())
        return parts if len(parts) > 1 else [value]

    for entry in raw_skills:
        if not entry:
            continue
        for token in re.split(r"[,;\r\n]+", str(entry)):
            raw = re.sub(r"\s+", " ", token.strip())
            if not raw:
                continue
            for part in split_known_sequence(raw):
                norm = normalize_skill(part)
                if not norm:
                    continue
                if norm.lower() in _AMBIGUOUS_NOISE_SKILLS:
                    warnings.append(
                        f"Skill '{part}' is unclear or generic; consider replacing it with a specific competency."
                    )
                if norm != part and not any(
                    c["field"] == "skills" and c["original"] == part for c in changes
                ):
                    changes.append({
                        "field": "skills",
                        "original": part,
                        "normalized": norm,
                        "reason": "Corrected skill spelling, spacing, or canonical casing.",
                    })
                if norm.lower() not in seen:
                    seen.add(norm.lower())
                    result.append(norm)

    return result, changes, warnings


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
    "engineering": (
        "engineering",
        "software",
        "technology",
        "tech",
        "information technology",
        "it",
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
    ),
    "human_resources": (
        "human resources",
        "human resource",
        "hr",
        "people",
        "people ops",
        "talent",
        "recruiting",
        "recruitment",
        "l&d",
    ),
    "finance": (
        "finance",
        "accounting",
        "accounts",
        "accountant",
        "payroll",
        "audit",
        "tax",
        "treasury",
        "fp&a",
    ),
    "sales": (
        "sales",
        "business development",
        "account executive",
        "revenue",
        "partnerships",
    ),
    "marketing": (
        "marketing",
        "growth",
        "brand",
        "seo",
        "sem",
        "public relations",
        "communications",
    ),
    "design": (
        "design",
        "ui/ux",
        "ux",
        "ui",
        "creative",
        "graphic",
    ),
    "legal": (
        "legal",
        "compliance",
        "regulatory",
        "counsel",
    ),
    "operations": (
        "operations",
        "supply chain",
        "logistics",
        "procurement",
        "facilities",
    ),
    "support": (
        "customer support",
        "customer success",
        "technical support",
        "helpdesk",
        "service desk",
    ),
    "data": (
        "data science",
        "data analytics",
        "analytics",
        "business intelligence",
        "machine learning",
        "artificial intelligence",
    ),
}

_DOMAIN_DISPLAY_NAMES: dict[str, str] = {
    "engineering": "Engineering",
    "human_resources": "Human Resources",
    "finance": "Finance",
    "sales": "Sales",
    "marketing": "Marketing",
    "design": "Design",
    "legal": "Legal",
    "operations": "Operations",
    "support": "Customer Support",
    "data": "Data & Analytics",
}


def _classify_functional_domain(text: str | None) -> str | None:
    """Classify a category, department, or title string into a canonical functional domain."""
    clean = re.sub(r"[^a-z0-9/&+\s-]", " ", (text or "").lower()).strip()
    if not clean:
        return None
    for domain, keywords in _DOMAIN_KEYWORDS.items():
        for kw in keywords:
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", clean):
                return domain
    return None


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

    if cat_clean and dept_clean and cat_domain and dept_domain and cat_domain != dept_domain:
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
    elif dept_clean and title_clean and dept_domain and title_domain and dept_domain != title_domain:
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

    return {
        "company_id": str(comp.id),
        "name": company_name,
        "industry": industry,
        "domain": prof.get("domain"),
        "website": website or None,
        "description": str(description).strip() or None,
        "culture": str(culture).strip() or None,
        "office_locations": locations,
        "approved_benefits": approved_benefits,
        "work_policies": work_policies,
    }
