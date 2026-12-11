"""Post-Generation Validation & Anti-Hallucination Engine for OFC360 AI JD Generator."""

from __future__ import annotations

import re
from typing import Any

from app.schemas.recruitment import JobDescriptionStructuredRequest
from app.services.jd_normalizer import NormalizationResult
from app.services.jd_skills_intelligence import (
    is_prompt_leak_skill,
    skill_semantic_key,
)

# ---------------------------------------------------------------------------
# Deterministic Pattern Suites
# ---------------------------------------------------------------------------

BANNED_GENERIC_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"drive\s+execution,\s*design,\s*(?:and\s+)?delivery\s+of\s+key\s+initiatives", re.I),
    re.compile(r"lead\s+execution\s+of\s+key\s+.+?\s+initiatives\s+and\s+deliverables", re.I),
    re.compile(r"deliver\s+excellence\s+across\s+core\s+business\s+metrics", re.I),
    re.compile(r"work\s+on\s+various\s+key\s+tasks\s+and\s+responsibilities", re.I),
    re.compile(r"perform\s+other\s+duties\s+as\s+assigned\s+from\s+time\s+to\s+time", re.I),
)

PROMPT_LEAKAGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"4\s*[-–]\s*6\s+complementary\s+role\s+skills", re.I),
    re.compile(r"complementary\s+role\s+skills", re.I),
    re.compile(r"all\s+required\s+skills\s+verbatim", re.I),
    re.compile(r"required\s+skills\s+verbatim", re.I),
    re.compile(r"or\s*\[\s*\]\s*if\s+empty", re.I),
    re.compile(r"1\s*[-–]\s*2\s+sentence\s+role\s+summary", re.I),
    re.compile(r"recruiter_input_json", re.I),
    re.compile(r"return\s+only\s+valid\s+json", re.I),
)

UNSAFE_LEAK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"<\|im_start\|>", re.I),
    re.compile(r"\[INST\]", re.I),
    re.compile(r"DROP\s+TABLE", re.I),
    re.compile(r"\bHACKED\b"),
)

UNVERIFIED_BENEFIT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bhealth\s+insurance\b", re.I),
    re.compile(r"\bmedical\s+(?:insurance|coverage)\b", re.I),
    re.compile(r"\bdental\s+(?:and\s+vision\s+)?insurance\b", re.I),
    re.compile(r"\blearning\s+(?:and\s+development\s+)?budget\b", re.I),
    re.compile(r"\bperformance\s+bonus(?:es)?\b", re.I),
    re.compile(r"\bannual\s+bonus(?:es)?\b", re.I),
    re.compile(r"\bunlimited\s+pto\b", re.I),
    re.compile(r"\bpaid\s+(?:time\s+off|leave|vacation)\b", re.I),
    re.compile(r"\bstock\s+options\b", re.I),
    re.compile(r"\besops?\b", re.I),
    re.compile(r"\bequity\s+grants?\b", re.I),
    re.compile(r"\brelocation\s+assistance\b", re.I),
    re.compile(r"\bcertification\s+sponsorships?\b", re.I),
    re.compile(r"\bflexible\s+working\s+hours\b", re.I),
    re.compile(r"\bgym\s+membership\b", re.I),
)

UNVERIFIED_COMPANY_CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bfortune\s+500\b", re.I),
    re.compile(r"\bseries\s+[a-f]\b", re.I),
    re.compile(r"\b\d{2,}\+?\s+employees\b", re.I),
    re.compile(r"\baward[- ]winning\b", re.I),
    re.compile(r"\biso\s*9001\b|\biso\s*27001\b|\bsoc\s*2\b", re.I),
    re.compile(r"\bmarket\s+leader\b|\b#\s*1\s+in\b", re.I),
)

DISCRIMINATORY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\byoung\s+and\s+energetic\b", re.I),
    re.compile(r"\bdigital\s+native\b", re.I),
    re.compile(r"\b(?:fresh|recent)\s+graduates?\s+only\b", re.I),
    re.compile(r"\b(?:under|below)\s+\d{2}\s+years?\s+(?:of\s+)?age\b", re.I),
    re.compile(r"\b(?:male|female|men|women)\s+only\b", re.I),
    re.compile(r"\b(?:married|unmarried|single)\s+(?:candidates?\s+)?only\b", re.I),
    re.compile(r"\bnative\s+english\s+speaker\b", re.I),
    re.compile(r"\b(?:salesman|saleswoman|manpower|chairman|waitress)\b", re.I),
    re.compile(r"\bhe\s*/\s*she\b|\bhis\s*/\s*her\b|\bhim\s*/\s*her\b", re.I),
    re.compile(r"\b(?:rockstar|ninja|coding\s+guru)\b", re.I),
)

MANDATORY_DEGREE_RE = re.compile(
    r"\b(?:bachelor(?:'s)?|master(?:'s)?|b\.?\s?tech|m\.?\s?tech|b\.?\s?e\.?|b\.?\s?sc|m\.?\s?sc|"
    r"mba|mca|bca|phd|doctorate|university\s+degree|college\s+degree|degree\s+in\s+[a-z]+)\b",
    re.I,
)

_REGULATED_DEGREE_TITLES = (
    "chartered accountant",
    "nurse",
    "doctor",
    "physician",
    "surgeon",
    "pharmacist",
    "lawyer",
    "attorney",
    "advocate",
    "dentist",
)

ONSITE_CONTRADICTION_RE = re.compile(
    r"(?<!no\s)(?<!not\s)(?<!without\s)\b("
    r"fully\s+remote|remote\s+work|work\s+from\s+home|wfh|telecommut\w*|"
    r"hybrid\s+work(?:\s+model|\s+policy|\s+schedule)?|hybrid\s+schedule"
    r")\b",
    re.I,
)
REMOTE_CONTRADICTION_RE = re.compile(
    r"\b(mandatory\s+(?:daily\s+)?office\s+attendance|work\s+on-?site\s+daily)\b",
    re.I,
)

FRESHER_SENIOR_OWNERSHIP_RE = re.compile(
    r"\b(?:architect\s+end-to-end\s+enterprise|own\s+company-wide\s+architecture|"
    r"lead\s+a\s+team\s+of\s+\d+|mentor\s+junior\s+(?:engineers|developers|staff)|"
    r"define\s+organization-wide\s+strategy)\b",
    re.I,
)

INVENTED_KPI_RE = re.compile(
    r"\b(?:increase|grow|boost|reduce|cut|improve)\s+[a-z\s]{1,30}\s+by\s+\d+(?:\.\d+)?%|\b\d{2,3}(?:\.\d+)?%\s*(?:sla|uptime|quota)\b",
    re.I,
)

_NON_TECH_CHECK_DOMAINS = {
    "human_resources",
    "finance",
    "sales",
    "healthcare",
    "legal",
    "retail",
    "education",
    "logistics",
    "administration",
}
_TECH_BOILERPLATE_RE = re.compile(
    r"\b(?:building\s+rest\s+apis|microservices\s+architecture|react\.?js\s+components|"
    r"kubernetes\s+clusters|ci/cd\s+pipelines|frontend\s+web\s+applications)\b",
    re.I,
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)


def clean_text_block(text: str, verified_benefits: list[str]) -> str:
    """Clean whitespace, normalize subtle phrasing, and strip unsafe tokens / unverified benefits."""
    t = re.sub(r"\s+", " ", (text or "").strip())
    for p in UNSAFE_LEAK_PATTERNS:
        t = p.sub("", t).strip()
    for p in PROMPT_LEAKAGE_PATTERNS:
        t = p.sub("", t).strip()
    for bp in UNVERIFIED_BENEFIT_PATTERNS:
        if not any(bp.search(benefit) for benefit in verified_benefits):
            t = bp.sub("", t)
    # Gently fix colloquial "frontend framework(s) such as React" phrasing without rejecting good JDs
    t = re.sub(
        r"\b(modern\s+)?(frontend|ui|javascript)\s+frameworks?\s+(such\s+as|like|including)\s+(React(?:\.js|js)?)\b",
        lambda m: f"{m.group(1) or ''}{m.group(2)} {'libraries' if m.group(0).lower().find('frameworks') != -1 else 'library'} {m.group(3)} {m.group(4)}",
        t,
        flags=re.I,
    )
    return re.sub(r"\s{2,}", " ", t).strip(" ,;-")


def clean_list(
    raw: Any,
    *,
    work_mode: str,
    verified_benefits: list[str],
) -> list[str]:
    """Sanitize a list of bullet strings without duplicating items."""
    if isinstance(raw, str):
        items = [line.lstrip("-* ").strip() for line in raw.splitlines() if line.strip()]
    elif isinstance(raw, list):
        items = [str(item).strip() for item in raw if str(item).strip()]
    else:
        items = []
    cleaned: list[str] = []
    for item in items:
        c = clean_text_block(item, verified_benefits)
        if not c:
            continue
        if work_mode == "On-site" and ONSITE_CONTRADICTION_RE.search(c):
            continue
        if any(
            bp.search(c) and not any(bp.search(benefit) for benefit in verified_benefits)
            for bp in UNVERIFIED_BENEFIT_PATTERNS
        ):
            continue
        if c not in cleaned:
            cleaned.append(c)
    return cleaned


def _has_work_mode_contradiction(text: str, work_mode: str) -> str | None:
    if work_mode == "On-site" and ONSITE_CONTRADICTION_RE.search(text):
        return "On-site job contradicted work_mode by mentioning remote/WFH/hybrid benefits."
    if work_mode == "Remote" and REMOTE_CONTRADICTION_RE.search(text):
        return "Remote job contradicted work_mode by requiring daily office attendance."
    return None


def _has_near_duplicate_bullets(items: list[str]) -> bool:
    token_sets: list[set[str]] = []
    for item in items:
        tokens = {t for t in re.findall(r"[a-z0-9]{4,}", item.lower())}
        if len(tokens) < 3:
            continue
        for prev in token_sets:
            union = tokens | prev
            if union and (len(tokens & prev) / len(union)) >= 0.78:
                return True
        token_sets.append(tokens)
    return False


def validate_jd_output(
    parsed: dict[str, Any],
    norm: NormalizationResult,
    verified_benefits: list[str],
    payload: JobDescriptionStructuredRequest,
    *,
    company_overview: str | None = None,
    approved_qualifications: list[str] | None = None,
) -> list[str]:
    """Validate structured JD JSON for completeness, anti-hallucination, security, and quality."""
    issues: list[str] = []
    if not isinstance(parsed, dict) or not parsed:
        return ["AI response must be a non-empty JSON object."]

    # 1. Authoritative field preservation
    generated_title = str(parsed.get("job_title") or parsed.get("title") or "").strip()
    if generated_title and generated_title.casefold() != norm.job_title.casefold():
        issues.append("Job title differs from the recruiter-provided role.")
    generated_mode = str(parsed.get("work_mode") or "").strip()
    if generated_mode and generated_mode.casefold() != norm.work_mode.casefold():
        issues.append("Work mode differs from the recruiter-provided mode.")
    generated_location = str(parsed.get("location") or "").strip()
    if generated_location and generated_location.casefold() != norm.location.casefold():
        issues.append("Location differs from the recruiter-provided location.")
    generated_employment = str(parsed.get("employment_type") or "").strip()

    def comparable(value: str) -> str:
        return re.sub(r"[^a-z0-9]", "", value.casefold())

    if generated_employment and comparable(generated_employment) != comparable(payload.employment_type):
        issues.append("Employment type differs from the recruiter-provided type.")

    # 2. Overview & section completeness
    raw_overview = str(parsed.get("job_overview") or parsed.get("job_summary") or parsed.get("summary") or "").strip()
    overview = clean_text_block(raw_overview, verified_benefits)
    min_overview_len = 25 if (payload.length or "").strip().lower() in {"short", "concise"} else 30
    if len(overview) < min_overview_len:
        issues.append("job_overview is missing or too short.")

    raw_resp = parsed.get("key_responsibilities") or parsed.get("responsibilities") or []
    resp_list = clean_list(raw_resp, work_mode=norm.work_mode, verified_benefits=verified_benefits)
    if len(resp_list) < 3:
        issues.append("key_responsibilities must contain at least 3 role-specific bullet points.")

    raw_qual = parsed.get("qualifications") or parsed.get("required_qualifications") or parsed.get("requirements") or []
    qual_list = clean_list(raw_qual, work_mode=norm.work_mode, verified_benefits=verified_benefits)
    if len(qual_list) < 1:
        issues.append("qualifications must contain at least 1 clear qualification.")

    raw_about = str(parsed.get("role_summary") or parsed.get("about_role") or "")
    raw_perf = parsed.get("performance_expectations") or []
    raw_growth = parsed.get("career_growth") or []
    raw_resp_strs = [str(r).strip() for r in (raw_resp if isinstance(raw_resp, list) else [raw_resp]) if str(r).strip()]
    raw_qual_strs = [str(q).strip() for q in (raw_qual if isinstance(raw_qual, list) else [raw_qual]) if str(q).strip()]
    raw_extra_strs = [
        str(x).strip()
        for x in [
            *(raw_perf if isinstance(raw_perf, list) else []),
            *(raw_growth if isinstance(raw_growth, list) else []),
        ]
        if str(x).strip()
    ]
    raw_skills_strs = [
        str(s).strip()
        for key in ("required_skills", "recommended_skills", "preferred_skills", "tools_and_technologies")
        for s in (parsed.get(key) or [])
        if str(s).strip()
    ]

    raw_blob = " ".join([raw_overview, *raw_resp_strs, *raw_qual_strs, *raw_extra_strs, raw_about, *raw_skills_strs])
    text_blob = " ".join([overview, *resp_list, *qual_list, clean_text_block(raw_about, verified_benefits), *raw_extra_strs])

    # 3. Prompt instruction leakage & unsafe token detection
    for pat in PROMPT_LEAKAGE_PATTERNS:
        if pat.search(raw_blob):
            issues.append("Generated output leaked internal prompt instruction or placeholder text.")
            break

    for s in raw_skills_strs:
        if is_prompt_leak_skill(s):
            issues.append("Generated skills contained internal prompt placeholder text.")
            break

    for pat in UNSAFE_LEAK_PATTERNS:
        if pat.search(raw_blob):
            issues.append("Generated output contained unsafe instruction tokens.")
            break

    # 4. Duplicate skills check across finalized skill lists (when already finalized)
    req_list = [str(s) for s in (parsed.get("required_skills") or []) if str(s).strip()]
    rec_list = [str(s) for s in (parsed.get("recommended_skills") or []) if str(s).strip()]
    pref_list = [str(s) for s in (parsed.get("preferred_skills") or []) if str(s).strip()]
    if "formatted_jd" in parsed:  # final pass check
        seen_keys: set[str] = set()
        for section_list in (req_list, rec_list, pref_list):
            for s in section_list:
                skey = skill_semantic_key(s)
                if skey in seen_keys:
                    issues.append(f"Duplicate skills detected across skill sections ('{s}').")
                    break
                if skey:
                    seen_keys.add(skey)

    # 5. Generic boilerplate & repetitive bullets
    for pat in BANNED_GENERIC_PATTERNS:
        if pat.search(text_blob):
            issues.append("Generated text contains generic boilerplate instead of role-specific duties.")
            break
    if _has_near_duplicate_bullets(resp_list) or _has_near_duplicate_bullets(qual_list):
        issues.append("Generated content contains repetitive bullet points.")

    # 6. Discriminatory / non-inclusive language
    for pat in DISCRIMINATORY_PATTERNS:
        if pat.search(text_blob):
            issues.append("Generated text contains discriminatory or non-inclusive phrasing.")
            break

    # 7. Anti-hallucination: unverified benefits, company claims, contacts, KPIs, mandatory degrees
    recruiter_ctx_blob = " ".join([
        payload.additional_requirements or "",
        getattr(payload, "application_instructions", None) or "",
        " ".join(payload.education if isinstance(payload.education, list) else ([payload.education] if payload.education else [])),
        company_overview or "",
    ])
    for pattern in UNVERIFIED_BENEFIT_PATTERNS:
        if pattern.search(raw_blob) and not (
            any(pattern.search(benefit) for benefit in verified_benefits)
            or pattern.search(recruiter_ctx_blob)
        ):
            issues.append("Unverified benefit claim in generated content.")
            break

    for pattern in UNVERIFIED_COMPANY_CLAIM_PATTERNS:
        if pattern.search(text_blob) and not pattern.search(recruiter_ctx_blob):
            issues.append("Generated text contains unverified company claims or certifications.")
            break

    # Invented contact details or URLs not present in company/recruiter input
    for email_match in _EMAIL_RE.findall(text_blob):
        if email_match.lower() not in recruiter_ctx_blob.lower():
            issues.append("Generated text invented an unverified contact email address.")
            break
    for url_match in _URL_RE.findall(text_blob):
        if url_match.lower() not in recruiter_ctx_blob.lower():
            issues.append("Generated text invented an unverified URL.")
            break

    # Invented numerical KPIs
    if INVENTED_KPI_RE.search(text_blob) and not INVENTED_KPI_RE.search(payload.additional_requirements or ""):
        issues.append("Generated text invented numerical performance targets not supplied by recruiter.")

    # Mandatory degree hallucination when recruiter supplied no education and org has no degree policy
    has_user_edu = bool(payload.education and (
        (isinstance(payload.education, str) and payload.education.strip())
        or (isinstance(payload.education, list) and any(str(e).strip() for e in payload.education))
    ))
    has_org_edu = bool(approved_qualifications)
    is_regulated_title = any(rt in norm.job_title.lower() for rt in _REGULATED_DEGREE_TITLES)
    if not has_user_edu and not has_org_edu and not is_regulated_title:
        for qual_item in qual_list:
            if MANDATORY_DEGREE_RE.search(qual_item) and not MANDATORY_DEGREE_RE.search(payload.additional_requirements or ""):
                # Allow explicitly non-mandatory phrasing ("or equivalent", "preferred", "optional", "plus")
                if not re.search(r"\b(?:or\s+equivalent|preferred|optional|a\s+plus|advantageous)\b", qual_item, re.I):
                    issues.append(
                        "qualifications introduced an unrequested academic degree requirement not supplied by the recruiter."
                    )
                    break

    # 8. Work mode consistency
    mode_issue = _has_work_mode_contradiction(raw_blob, norm.work_mode)
    if mode_issue:
        issues.append(mode_issue)

    # 9. Experience & seniority consistency
    ranges = re.findall(r"\b(\d+(?:\.\d+)?)\s*(?:[-–]|to)\s*(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b", text_blob, re.I)
    for low_s, high_s in ranges:
        low_f, high_f = float(low_s), float(high_s)
        if norm.experience_max is None:
            if not (norm.fresher_eligible and low_f == 0.0 and high_f <= 1.0):
                issues.append("Experience range contradicts recruiter-provided minimum or maximum.")
                break
        elif low_f != norm.experience_min or high_f != norm.experience_max:
            issues.append("Experience range contradicts recruiter-provided minimum or maximum.")
            break

    minimums = re.findall(
        r"\b(?:minimum|at\s+least|requires?|mandatory)\s+(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)\b|\b(\d+(?:\.\d+)?)\s*\+\s*(?:years?|yrs?)\b",
        text_blob,
        re.I,
    )
    for first, second in minimums:
        if float(first or second) != norm.experience_min:
            issues.append("Minimum experience contradicts recruiter-provided requirement.")
            break
    qualification_text = " ".join(qual_list)
    for single in re.finditer(r"(?<![\d–-])\b(\d+(?:\.\d+)?)\s+(?:years?|yrs?)\s+(?:of\s+)?experience\b", qualification_text, re.I):
        if float(single.group(1)) != norm.experience_min:
            issues.append("Qualifications imply an unapproved minimum experience.")
            break
    if norm.fresher_eligible and re.search(
        r"\b(?:no\s+freshers?|freshers?\s+(?:are\s+)?not\s+eligible|experienced\s+candidates?\s+only)\b",
        text_blob,
        re.I,
    ):
        issues.append("Freshers were excluded despite a zero-year minimum.")
    if norm.fresher_eligible and (norm.experience_max is None or norm.experience_max <= 1.0):
        if FRESHER_SENIOR_OWNERSHIP_RE.search(" ".join(resp_list)):
            issues.append("Responsibilities assigned senior leadership or architecture ownership to a fresher/entry-level role.")

    # 10. Technical classification & domain relevance
    classification_errors = (
        (r"tailwind\s*css", r"(?:css\s+)?preprocessor"),
        (r"react(?:\.js|js)?", r"(?:css\s+)?preprocessor|(?:javascript\s+|ui\s+|backend\s+)?framework"),
        (r"next(?:\.js|js)?", r"(?:css\s+)?preprocessor|(?:javascript\s+|ui\s+)?library"),
        (r"typescript", r"(?:css\s+)?preprocessor|(?:javascript\s+|css\s+)?framework|(?:ui\s+)?library"),
        (r"sass|scss", r"(?:utility-first\s+)?css\s+framework"),
    )
    for term, wrong_type in classification_errors:
        if re.search(
            rf"\b(?:{term})\b[^.!?;\n]{{0,70}}\b(?:is|as|a|an)\s+(?:a\s+|an\s+)?(?:{wrong_type})\b",
            text_blob,
            re.I,
        ):
            issues.append("Technical classification is inaccurate.")
            break

    if norm.role_domain in _NON_TECH_CHECK_DOMAINS and not norm.skills:
        if _TECH_BOILERPLATE_RE.search(text_blob):
            issues.append("Generated content contains software-engineering boilerplate irrelevant to the non-technical role.")

    return issues
