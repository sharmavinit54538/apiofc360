"""Advanced Skills Intelligence Pipeline for OFC360 AI Job Description Generator.

Provides:
- Case-insensitive & whitespace normalization
- Canonical spelling and industry-standard naming
- Alias & semantic equivalence detection (e.g., React / ReactJS / React.js)
- Prompt-placeholder & noise-token filtering
- Role-domain relevance validation
- Cross-section deduplication while preserving recruiter required skills
"""

from __future__ import annotations

import re
from typing import Iterable

# ---------------------------------------------------------------------------
# Canonical Skill Map (Tech + Non-Tech Domains)
# ---------------------------------------------------------------------------

CANONICAL_SKILL_MAP: dict[str, str] = {
    # Frontend & UI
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
    "sass/scss": "SASS/SCSS",
    "responsive design": "Responsive Web Design",
    "responsive web design": "Responsive Web Design",
    "figma": "Figma",
    "adobe xd": "Adobe XD",
    "photoshop": "Adobe Photoshop",
    "illustrator": "Adobe Illustrator",
    "indesign": "Adobe InDesign",
    "ui/ux": "UI/UX Design",
    "wireframing": "Wireframing & Prototyping",
    "prototyping": "Wireframing & Prototyping",
    # Backend & Systems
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
    "java": "Java",
    "spring": "Spring Boot",
    "springboot": "Spring Boot",
    "spring boot": "Spring Boot",
    "c++": "C++",
    "cpp": "C++",
    "c#": "C#",
    "csharp": "C#",
    "golang": "Go",
    "go": "Go",
    "graphql": "GraphQL",
    "graph ql": "GraphQL",
    "rest": "REST APIs",
    "restful": "REST APIs",
    "rest api": "REST APIs",
    "rest apis": "REST APIs",
    "restful apis": "REST APIs",
    "rest api integration": "REST API Integration",
    # Databases
    "postgres": "PostgreSQL",
    "postgresql": "PostgreSQL",
    "postgress": "PostgreSQL",
    "postgre": "PostgreSQL",
    "postgre sql": "PostgreSQL",
    "psql": "PostgreSQL",
    "mongodb": "MongoDB",
    "mongo db": "MongoDB",
    "mongo": "MongoDB",
    "redis": "Redis",
    "sql": "SQL",
    "mysql": "MySQL",
    "my sql": "MySQL",
    "nosql": "NoSQL",
    # DevOps, Cloud & QA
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
    "git": "Git",
    "github": "GitHub",
    "gitlab": "GitLab",
    "ci/cd": "CI/CD",
    "cicd": "CI/CD",
    "ci cd": "CI/CD",
    "terraform": "Terraform",
    "kafka": "Apache Kafka",
    "spark": "Apache Spark",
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
    # Data, AI & Cybersecurity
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
    "siem": "SIEM",
    "soc": "SOC Monitoring",
    "owasp": "OWASP",
    "iso 27001": "ISO 27001",
    "iam": "Identity & Access Management (IAM)",
    # Finance, HR, Sales, Operations, Healthcare, Education, Legal
    "excel": "Microsoft Excel",
    "ms excel": "Microsoft Excel",
    "microsoft excel": "Microsoft Excel",
    "tally": "Tally ERP",
    "tally erp": "Tally ERP",
    "gst": "GST Compliance",
    "ifrs": "IFRS",
    "gaap": "GAAP",
    "sap fico": "SAP FICO",
    "hris": "HRIS",
    "crm": "CRM",
    "salesforce": "Salesforce",
    "hubspot": "HubSpot",
    "seo": "SEO",
    "sem": "SEM",
    "ga4": "Google Analytics",
    "google analytics": "Google Analytics",
    "google analytics 4": "Google Analytics",
    "erp": "ERP Systems",
    "wms": "Warehouse Management System (WMS)",
    "autocad": "AutoCAD",
    "six sigma": "Six Sigma",
    "hipaa": "HIPAA Compliance",
    "ehr": "EMR/EHR Systems",
    "emr": "EMR/EHR Systems",
    "emr/ehr": "EMR/EHR Systems",
}

# Semantic equivalence keys: aliases & generic category duplicates map to the same canonical concept key
SEMANTIC_EQUIVALENCE_GROUPS: dict[str, str] = {
    "react": "react",
    "reactjs": "react",
    "react.js": "react",
    "react js": "react",
    "react framework": "react",
    "react library": "react",
    "node": "nodejs",
    "nodejs": "nodejs",
    "node.js": "nodejs",
    "node js": "nodejs",
    "typescript": "typescript",
    "ts": "typescript",
    "javascript": "javascript",
    "js": "javascript",
    "ecmascript": "javascript",
    "es6": "javascript",
    "python": "python",
    "py": "python",
    "python3": "python",
    "postgres": "postgresql",
    "postgresql": "postgresql",
    "psql": "postgresql",
    "k8s": "kubernetes",
    "kubernetes": "kubernetes",
    "ci/cd": "cicd",
    "cicd": "cicd",
    "continuous integration": "cicd",
    "continuous delivery": "cicd",
    "continuous integration/continuous deployment": "cicd",
    "sass": "sass_scss",
    "scss": "sass_scss",
    "sass/scss": "sass_scss",
    "css preprocessor": "sass_scss",
    "css preprocessors": "sass_scss",
    "css": "css",
    "css3": "css",
    "html": "html",
    "html5": "html",
    "tailwind": "tailwind",
    "tailwindcss": "tailwind",
    "tailwind css": "tailwind",
    "rest": "rest_api",
    "restful": "rest_api",
    "rest api": "rest_api",
    "rest apis": "rest_api",
    "restful apis": "rest_api",
    "rest api integration": "rest_api",
    "aws": "aws",
    "amazon web services": "aws",
    "gcp": "gcp",
    "google cloud": "gcp",
    "google cloud (gcp)": "gcp",
    "azure": "azure",
    "microsoft azure": "azure",
    "excel": "excel",
    "ms excel": "excel",
    "microsoft excel": "excel",
    "tally": "tally",
    "tally erp": "tally",
    "google analytics": "google_analytics",
    "google analytics 4": "google_analytics",
    "ga4": "google_analytics",
    "emr": "emr_ehr",
    "ehr": "emr_ehr",
    "emr/ehr": "emr_ehr",
    "emr/ehr systems": "emr_ehr",
    "llm": "llms",
    "llms": "llms",
    "large language models": "llms",
    "rag": "rag",
    "retrieval augmented generation": "rag",
    "retrieval-augmented generation": "rag",
    "responsive design": "responsive_design",
    "responsive web design": "responsive_design",
    "ui/ux": "ui_ux",
    "ui/ux design": "ui_ux",
    "wireframing": "wireframing",
    "prototyping": "wireframing",
    "wireframing & prototyping": "wireframing",
}

_AMBIGUOUS_NOISE_SKILLS = {"dev", "tech", "work", "misc", "other", "na", "n/a", "none", "test", "tbd"}

# Prompt instruction/placeholder fragments that must NEVER appear in skills (triggers validation failure)
_PROMPT_LEAK_SKILL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"complementary\s+role\s+skills?", re.I),
    re.compile(r"required\s+skills?\s+verbatim", re.I),
    re.compile(r"\bor\s*\[\s*\]\s*if\s+empty\b", re.I),
    re.compile(r"^\d+\s*[-–]\s*\d+\s+", re.I),
    re.compile(r"^(?:skill|item|example|placeholder)\s*\d*$", re.I),
    re.compile(r"\b(?:return\s+only|valid\s+json|json\s+schema|recruiter_input)\b", re.I),
)

# Overly generic category labels stripped quietly from AI suggestions without failing the whole response
_GENERIC_CATEGORY_SKILL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:frontend\s+frameworks?|backend\s+frameworks?|javascript\s+frameworks?|css\s+frameworks?|ui\s+frameworks?|programming\s+languages?|databases?|cloud\s+platforms?|css\s+preprocessors?|frontend\s+build\s+tools?|build\s+tools?|state\s+management\s+libraries?|testing\s+frameworks?|version\s+control\s+systems?)$", re.I),
)

_PLACEHOLDER_SKILL_PATTERNS: tuple[re.Pattern[str], ...] = (
    *_PROMPT_LEAK_SKILL_PATTERNS,
    *_GENERIC_CATEGORY_SKILL_PATTERNS,
)

# Role-domain incompatible skill hints to prevent cross-domain hallucinations
_NON_TECH_DOMAINS = {
    "human_resources",
    "finance",
    "sales",
    "marketing",
    "healthcare",
    "legal",
    "retail",
    "education",
    "administration",
    "logistics",
    "customer_support",
}
_PURE_CODING_SKILLS = {
    "react",
    "nextjs",
    "vue.js",
    "angular",
    "tailwind",
    "sass_scss",
    "css",
    "html",
    "fastapi",
    "django",
    "flask",
    "spring boot",
    "kubernetes",
    "terraform",
    "c++",
    "c#",
    "selenium",
    "playwright",
}


def is_prompt_leak_skill(raw: str) -> bool:
    """Return True only if a skill string is an echoed prompt instruction or placeholder."""
    clean = re.sub(r"\s+", " ", (raw or "").strip())
    if not clean or "..." in clean or clean.startswith("[") or clean.endswith("]"):
        return True
    return any(p.search(clean) for p in _PROMPT_LEAK_SKILL_PATTERNS)


def is_placeholder_or_junk_skill(raw: str) -> bool:
    """Return True if a skill string is an echoed prompt instruction, placeholder, generic category, or empty junk."""
    clean = re.sub(r"\s+", " ", (raw or "").strip())
    if not clean or len(clean) > 80:
        return True
    if clean.lower() in _AMBIGUOUS_NOISE_SKILLS:
        return True
    if "..." in clean or clean.startswith("[") or clean.endswith("]"):
        return True
    return any(p.search(clean) for p in _PLACEHOLDER_SKILL_PATTERNS)


def skill_semantic_key(skill: str) -> str:
    """Return a canonical semantic key for alias and duplicate detection."""
    clean = re.sub(r"\s+", " ", (skill or "").strip().lower())
    if not clean:
        return ""
    if clean in SEMANTIC_EQUIVALENCE_GROUPS:
        return SEMANTIC_EQUIVALENCE_GROUPS[clean]
    compact = re.sub(r"[-_\s]+", " ", clean).strip()
    if compact in SEMANTIC_EQUIVALENCE_GROUPS:
        return SEMANTIC_EQUIVALENCE_GROUPS[compact]
    # Strip trailing .js / js suffix for matching unknown JS frameworks
    stripped = re.sub(r"\.?js$", "", compact).strip()
    if stripped in SEMANTIC_EQUIVALENCE_GROUPS:
        return SEMANTIC_EQUIVALENCE_GROUPS[stripped]
    return re.sub(r"[^a-z0-9+#]", "", compact)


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


def normalize_skill_list(raw_skills: list[str], *, preserve_original_valid: bool = False) -> tuple[list[str], list[dict[str, str]], list[str]]:
    """Normalize & deduplicate skills semantically while recording changes and flagging unclear entries."""
    result: list[str] = []
    seen_keys: set[str] = set()
    changes: list[dict[str, str]] = []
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
                display = part if (preserve_original_valid and part.lower() == norm.lower()) else norm
                if display != part and not any(
                    c["field"] == "skills" and c["original"] == part for c in changes
                ):
                    changes.append({
                        "field": "skills",
                        "original": part,
                        "normalized": display,
                        "reason": "Corrected skill spelling, spacing, or canonical casing.",
                    })
                skey = skill_semantic_key(norm)
                if skey and skey not in seen_keys:
                    seen_keys.add(skey)
                    result.append(display)

    return result, changes, warnings


def filter_ai_suggested_skills(
    candidates: Iterable[str],
    *,
    excluded_keys: set[str],
    role_domain: str | None = None,
    max_items: int = 6,
) -> list[str]:
    """Filter AI-generated skill suggestions: remove placeholders, semantic duplicates, and domain-mismatched junk."""
    cleaned: list[str] = []
    local_seen: set[str] = set(excluded_keys)
    is_non_tech = role_domain in _NON_TECH_DOMAINS

    for raw in candidates:
        s = re.sub(r"\s+", " ", str(raw or "").strip())
        if not s or is_placeholder_or_junk_skill(s):
            continue
        norm = normalize_skill(s)
        if not norm or is_placeholder_or_junk_skill(norm):
            continue
        skey = skill_semantic_key(norm)
        if not skey or skey in local_seen:
            continue
        if is_non_tech and (skey in _PURE_CODING_SKILLS or norm.lower() in _PURE_CODING_SKILLS):
            continue
        local_seen.add(skey)
        cleaned.append(norm)
        if len(cleaned) >= max_items:
            break

    return cleaned
