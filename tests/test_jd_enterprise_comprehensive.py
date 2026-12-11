"""Comprehensive 50+ scenario enterprise test suite for OFC360 AI JD Generator."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.exceptions import AppException
from app.schemas.recruitment import JobDescriptionStructuredRequest
from app.services.jd_generator_service import JDGeneratorService
from app.services.jd_normalizer import extract_authorized_company_context, normalize_jd_inputs
from app.services.jd_skills_intelligence import (
    filter_ai_suggested_skills,
    is_placeholder_or_junk_skill,
    normalize_skill_list,
    skill_semantic_key,
)
from app.services.jd_validator import validate_jd_output


def _llm_resp(content: str | dict, *, model: str = "llama3.2:3b", finish_reason: str = "stop") -> SimpleNamespace:
    return SimpleNamespace(
        content=json.dumps(content) if isinstance(content, dict) else content,
        model=model,
        provider="ollama",
        finish_reason=finish_reason,
        prompt_tokens=300,
        completion_tokens=420,
        latency_ms=150.0,
        raw={},
    )


def _fresh_service(chat_full_mock) -> JDGeneratorService:
    svc = JDGeneratorService()
    svc.llm = MagicMock()
    svc.llm.default_model = "llama3.2:3b"
    svc.llm.chat_full = chat_full_mock
    return svc


# ---------------------------------------------------------------------------
# 1. Job Title Intelligence & Domain Mismatch (10 cases)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_title", "expected_title"),
    [
        ("forented dev", "Frontend Developer"),
        ("backened dev", "Backend Developer"),
        ("HR Manajor", "HR Manager"),
        ("Devops eng", "DevOps Engineer"),
        ("React Devloper", "React Developer"),
        ("sr forented dev", "Senior Frontend Developer"),
        ("chartred accountnt", "Chartered Accountant"),
        ("qa eng", "QA Engineer"),
        ("ai eng", "AI Engineer"),
        ("ops manager", "Operations Manager"),
    ],
)
def test_job_title_spelling_and_seniority_normalization(raw_title: str, expected_title: str):
    req = JobDescriptionStructuredRequest.model_validate({"job_title": raw_title})
    norm = normalize_jd_inputs(req)
    assert norm.job_title == expected_title


def test_ambiguous_title_emits_warning_without_guessing():
    req = JobDescriptionStructuredRequest.model_validate({"job_title": "developer"})
    norm = normalize_jd_inputs(req)
    assert norm.job_title == "Developer"
    assert any("ambiguous" in w.lower() for w in norm.validation_warnings)


def test_senior_title_with_fresher_experience_warns():
    req = JobDescriptionStructuredRequest.model_validate({
        "job_title": "Senior Frontend Developer",
        "experience_min": 0,
        "experience_max": 1,
        "experience_level": "Fresher",
    })
    norm = normalize_jd_inputs(req)
    assert any("contrasts" in w.lower() for w in norm.validation_warnings)


def test_cross_functional_payroll_specialist_in_finance_or_hr_no_false_mismatch():
    for dept in ("Human Resources", "Finance"):
        req = JobDescriptionStructuredRequest.model_validate({
            "job_title": "Payroll Specialist",
            "department": dept,
        })
        norm = normalize_jd_inputs(req)
        assert not any("different functional domains" in w for w in norm.validation_warnings)


# ---------------------------------------------------------------------------
# 2. Advanced Skills Intelligence & Placeholder Blocking (8 cases)
# ---------------------------------------------------------------------------


def test_alias_and_semantic_deduplication_across_required_recommended_preferred():
    req_skills, _, _ = normalize_skill_list(["React", "ReactJS", "react.js", "TypeScript", "TS"])
    assert req_skills == ["React.js", "TypeScript"]
    req_keys = {skill_semantic_key(s) for s in req_skills}

    ai_rec = filter_ai_suggested_skills(
        [
            "4-6 Complementary Role Skills",
            "All Required Skills Verbatim",
            "ReactJS",
            "React Framework",
            "Next.js",
            "SASS/SCSS",
            "CSS preprocessors",
            "Frontend Frameworks",
            "Tailwind CSS",
        ],
        excluded_keys=req_keys,
        role_domain="engineering",
    )
    assert "4-6 Complementary Role Skills" not in ai_rec
    assert "All Required Skills Verbatim" not in ai_rec
    assert "React.js" not in ai_rec
    assert "Frontend Frameworks" not in ai_rec
    assert "CSS preprocessors" not in ai_rec
    assert ai_rec == ["Next.js", "SASS/SCSS", "Tailwind CSS"]


def test_non_tech_domain_blocks_coding_hallucination_skills():
    filtered = filter_ai_suggested_skills(
        ["Patient Care", "React.js", "Kubernetes", "EMR/EHR", "Clinical Documentation"],
        excluded_keys=set(),
        role_domain="healthcare",
    )
    assert "React.js" not in filtered
    assert "Kubernetes" not in filtered
    assert filtered == ["Patient Care", "EMR/EHR Systems", "Clinical Documentation"]


@pytest.mark.parametrize(
    "bad_skill",
    [
        "4-6 complementary role skills",
        "All Required Skills Verbatim",
        "or [] if empty",
        "Frontend Frameworks",
        "placeholder",
        "N/A",
        "...",
    ],
)
def test_placeholder_skill_detector(bad_skill: str):
    assert is_placeholder_or_junk_skill(bad_skill) is True


# ---------------------------------------------------------------------------
# 3. Compensation & Salary Frequency Validation (5 cases)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("period", ["Hourly", "Daily", "Weekly", "Monthly", "Annual CTC"])
def test_supported_salary_periods_preserved(period: str):
    req = JobDescriptionStructuredRequest.model_validate({
        "job_title": "Accountant",
        "salary_min": 40000,
        "salary_max": 60000,
        "currency": "INR",
        "salary_period": period,
    })
    assert req.salary_period == period
    norm = normalize_jd_inputs(req)
    assert not any("payment frequency" in w.lower() for w in norm.validation_warnings)


def test_missing_salary_frequency_emits_warning_without_inventing():
    req = JobDescriptionStructuredRequest.model_validate({
        "job_title": "Accountant",
        "salary_min": 40000,
        "salary_max": 60000,
        "currency": "INR",
    })
    norm = normalize_jd_inputs(req)
    assert any("payment frequency" in w.lower() for w in norm.validation_warnings)


# ---------------------------------------------------------------------------
# 4. All 26 Representative Roles Across 18 Industries + Tones/Lengths (30+ cases)
# ---------------------------------------------------------------------------

ROLE_SCENARIOS = [
    ("Frontend Developer", "Software Engineering", "Engineering", "Fresher", 0, 1, ["React", "TypeScript"], "Professional", "Standard"),
    ("Backend Developer", "Software Engineering", "Engineering", "Mid-Level", 2, 4, ["Python", "FastAPI", "PostgreSQL"], "Technical", "Standard"),
    ("Full Stack Developer", "Software Engineering", "Engineering", "Senior", 5, 8, ["Node.js", "React", "PostgreSQL"], "Startup", "Detailed"),
    ("DevOps Engineer", "Information Technology", "Infrastructure", "Senior", 4, 7, ["Docker", "Kubernetes", "Terraform"], "Technical", "Standard"),
    ("AI/ML Engineer", "Artificial Intelligence", "AI Research", "Mid-Level", 2, 5, ["Python", "PyTorch", "LLMs"], "Technical", "Detailed"),
    ("Data Scientist", "Data Science", "Analytics", "Mid-Level", 3, 5, ["Python", "SQL", "scikit-learn"], "Professional", "Standard"),
    ("Cybersecurity Analyst", "Cybersecurity", "Security", "Mid-Level", 2, 4, ["SIEM", "ISO 27001", "OWASP"], "Formal", "Standard"),
    ("QA Engineer", "Software Engineering", "Quality Assurance", "Junior", 1, 3, ["Playwright", "API Testing"], "Concise", "Short"),
    ("HR Executive", "Human Resources", "Human Resources", "Fresher", 0, 1, ["HRIS", "Talent Acquisition"], "Friendly", "Standard"),
    ("HR Manager", "Human Resources", "Human Resources", "Manager", 5, 8, ["Employee Relations", "Performance Management"], "Corporate", "Detailed"),
    ("Payroll Specialist", "Human Resources", "Finance", "Associate", 2, 4, ["Payroll Processing", "Statutory Compliance"], "Formal", "Standard"),
    ("Accountant", "Finance and Accounting", "Finance", "Junior", 1, 3, ["Tally ERP", "GST Compliance"], "Formal", "Standard"),
    ("Chartered Accountant", "Finance and Accounting", "Finance", "Senior", 4, 7, ["Auditing", "IFRS", "Taxation"], "Corporate", "Detailed"),
    ("Sales Executive", "Sales and Marketing", "Sales", "Associate", 1, 3, ["B2B Sales", "CRM"], "Engaging", "Standard"),
    ("Marketing Manager", "Sales and Marketing", "Marketing", "Manager", 5, 7, ["SEO", "Google Analytics"], "Engaging", "Standard"),
    ("Business Analyst", "Information Technology", "Operations", "Mid-Level", 2, 5, ["SQL", "Power BI"], "Professional", "Standard"),
    ("Customer Support Executive", "Customer Support", "Customer Support", "Fresher", 0, 1, ["CRM", "Ticket Resolution"], "Friendly", "Short"),
    ("Operations Manager", "Operations", "Operations", "Manager", 5, 8, ["Process Improvement", "Vendor Management"], "Corporate", "Standard"),
    ("Product Manager", "Software Engineering", "Product", "Senior", 4, 7, ["Product Strategy", "Roadmapping"], "Startup", "Detailed"),
    ("UI/UX Designer", "Design", "Design", "Mid-Level", 2, 4, ["Figma", "Wireframing"], "Engaging", "Standard"),
    ("Graphic Designer", "Design", "Marketing", "Junior", 1, 3, ["Adobe Photoshop", "Adobe Illustrator"], "Friendly", "Short"),
    ("Nurse", "Healthcare", "Healthcare", "Mid-Level", 2, 5, ["Patient Care", "EMR/EHR"], "Professional", "Standard"),
    ("Teacher", "Education", "Education", "Associate", 1, 4, ["Curriculum Planning", "Classroom Management"], "Friendly", "Standard"),
    ("Manufacturing Engineer", "Manufacturing", "Manufacturing", "Mid-Level", 3, 6, ["Lean Manufacturing", "AutoCAD"], "Technical", "Standard"),
    ("Warehouse Manager", "Logistics", "Logistics", "Manager", 4, 7, ["WMS", "Inventory Management"], "Corporate", "Standard"),
    ("Chief Technology Officer", "Executive Management", "Executive Management", "C-Level", 12, 18, ["Technology Strategy", "Enterprise Architecture"], "Executive", "Detailed"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "category", "dept", "exp_level", "exp_min", "exp_max", "skills", "tone", "length"),
    ROLE_SCENARIOS,
)
async def test_26_industry_roles_end_to_end_structured_pipeline(
    title: str,
    category: str,
    dept: str,
    exp_level: str,
    exp_min: float,
    exp_max: float,
    skills: list[str],
    tone: str,
    length: str,
):
    """Verify all 26 representative roles across 18 industries produce clean, grounded, non-leaking structured JDs."""
    exp_phrase = "0–1 years" if exp_min == 0 else f"{int(exp_min)}–{int(exp_max)} years"
    # Note: for Chartered Accountant / Nurse regulated titles, qualification can mention license/charter; otherwise omit degree
    quals = (
        [f"{exp_phrase} of practical experience in {title} workflows.", "Demonstrated mastery of core domain responsibilities."]
        if "Chartered Accountant" not in title and "Nurse" not in title
        else [f"{exp_phrase} of clinical/professional practice.", f"Valid {title} registration/qualification."]
    )
    mock_payload = {
        "job_title": title,
        "job_overview": (
            f"We are seeking a {title} to join our {dept} function in Bengaluru and contribute directly to "
            f"core {category.lower()} deliverables with high accuracy and cross-functional collaboration."
        ),
        "role_summary": f"Deliver high-impact outcomes as a {title} within {dept}.",
        "key_responsibilities": [
            f"Execute primary {title} deliverables and maintain domain quality standards across daily workflows.",
            f"Collaborate with {dept} stakeholders and cross-functional peers to meet operational milestones.",
            f"Document processes, review outcomes, and continuously refine {category.lower()} practices.",
        ],
        "qualifications": quals,
        "required_skills": list(skills),
        "recommended_skills": ["Stakeholder Communication", "Documentation", *skills[:1]],
        "preferred_skills": ["Process Automation"],
        "tools_and_technologies": ["Microsoft Excel" if "Engineer" not in title else "Git"],
        "performance_expectations": ["Deliver timely, accurate work aligned with department standards."],
        "career_growth": ["Structured mentorship and domain progression opportunities based on performance."],
        "company_overview": None,
        "benefits": [],
    }
    svc = _fresh_service(AsyncMock(return_value=_llm_resp(mock_payload)))
    req = JobDescriptionStructuredRequest.model_validate({
        "job_title": title,
        "category": category,
        "department": dept,
        "experience_level": exp_level,
        "seniority_level": exp_level,
        "experience_min": exp_min,
        "experience_max": exp_max,
        "skills": skills,
        "tone": tone,
        "length": length,
        "location": "Bengaluru",
        "work_mode": "On-site",
        "salary_min": 50000,
        "salary_max": 90000,
        "currency": "INR",
        "salary_period": "Monthly",
    })
    ctx = {
        "company_id": str(uuid.uuid4()),
        "name": "Apex Enterprises",
        "industry": category,
        "description": "Apex Enterprises delivers specialized solutions across global markets.",
        "products_and_services": ["Enterprise Platform"],
        "office_locations": ["Bengaluru"],
        "approved_benefits": [],
    }
    res = await svc.generate_structured_jd(req, ctx)

    assert res.job_title == title
    assert res.department == dept
    assert "Stakeholder Communication" in res.recommended_skills
    assert f"- Department: {dept}" in res.formatted_jd
    assert "- Pay Frequency: Monthly" in res.formatted_jd
    assert "## About the Company" in res.formatted_jd
    assert "Apex Enterprises" in res.formatted_jd
    assert len(res.required_skills) == len(skills)
    # Zero duplicates between required, recommended, preferred
    all_keys = [skill_semantic_key(s) for s in [*res.required_skills, *res.recommended_skills, *res.preferred_skills]]
    assert len(all_keys) == len(set(all_keys))


# ---------------------------------------------------------------------------
# 5. Post-Generation Validator Anti-Hallucination & Safety Checks (10+ cases)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_override", "expected_issue_marker"),
    [
        ({"recommended_skills": ["4-6 Complementary Role Skills"]}, "prompt"),
        ({"recommended_skills": ["All Required Skills Verbatim"]}, "prompt"),
        ({"qualifications": ["Bachelor's degree in Computer Science required."]}, "academic degree"),
        ({"job_overview": "Our Fortune 500 award-winning team of 500 employees builds web apps."}, "company claims"),
        ({"key_responsibilities": ["Young and energetic developer to build features.", "Test code.", "Deploy apps."]}, "discriminatory"),
        ({"key_responsibilities": ["Increase conversion rate by 45% in Q1.", "Test code.", "Deploy apps."]}, "numerical performance"),
        ({"job_overview": "Apply directly to fakehr@inventedcorp.io for fast-track review."}, "email"),
        ({"job_overview": "Visit https://invented-careers.example.com to submit application."}, "url"),
        ({"key_responsibilities": [
            "Develop responsive user interfaces using semantic HTML5 and CSS3.",
            "Develop responsive user interfaces using semantic HTML5 and CSS3 standards.",
            "Collaborate with peers across engineering teams.",
        ]}, "repetitive"),
        ({"key_responsibilities": [
            "Architect end-to-end enterprise systems across all business units.",
            "Build UI components.",
            "Write tests.",
        ]}, "senior leadership"),
    ],
)
def test_post_generation_validator_rejects_hallucinations_and_leaks(bad_override: dict, expected_issue_marker: str):
    req = JobDescriptionStructuredRequest.model_validate({
        "job_title": "Frontend Developer",
        "experience_min": 0,
        "experience_max": 1,
        "experience_level": "Fresher",
        "location": "Hyderabad",
        "work_mode": "On-site",
    })
    norm = normalize_jd_inputs(req)
    base = {
        "job_title": "Frontend Developer",
        "job_overview": "Join our engineering team in Hyderabad to build responsive, accessible web interfaces.",
        "key_responsibilities": [
            "Build reusable UI components using HTML5 and CSS3.",
            "Collaborate with designers and backend engineers in Hyderabad.",
            "Write unit tests and debug browser layout issues.",
        ],
        "qualifications": [
            "0–1 years of experience; freshers with strong fundamentals are welcome.",
        ],
        "required_skills": [],
        "recommended_skills": ["HTML5", "CSS3", "JavaScript"],
        "preferred_skills": ["TypeScript"],
    }
    base.update(bad_override)
    issues = validate_jd_output(base, norm, [], req)
    assert any(expected_issue_marker in i.lower() for i in issues), f"Expected '{expected_issue_marker}' in {issues}"


def test_non_tech_role_rejects_software_boilerplate():
    req = JobDescriptionStructuredRequest.model_validate({
        "job_title": "Registered Nurse",
        "category": "Healthcare",
        "department": "Healthcare",
        "experience_min": 2,
        "experience_max": 4,
    })
    norm = normalize_jd_inputs(req)
    bad = {
        "job_title": "Registered Nurse",
        "job_overview": "Join our clinical unit to deliver patient care and building REST APIs for hospital systems.",
        "key_responsibilities": [
            "Monitor patient vitals and administer medications accurately.",
            "Maintain electronic medical records.",
            "Coordinate with physicians during rounds.",
        ],
        "qualifications": ["2–4 years of clinical nursing experience."],
        "required_skills": [],
        "recommended_skills": ["Patient Care"],
        "preferred_skills": [],
    }
    issues = validate_jd_output(bad, norm, [], req)
    assert any("non-technical role" in i.lower() for i in issues)


@pytest.mark.asyncio
async def test_missing_company_profile_omits_about_company_section():
    svc = _fresh_service(AsyncMock(return_value=_llm_resp({
        "job_title": "Data Analyst",
        "job_overview": "Analyze operational datasets, build clear dashboards, and support stakeholder reporting across departments.",
        "key_responsibilities": [
            "Query relational databases with SQL to extract clean business metrics.",
            "Build interactive dashboards and weekly operational reports.",
            "Validate data quality and partner with business teams on data definitions.",
        ],
        "qualifications": ["1–3 years of experience in data analysis and SQL reporting."],
        "required_skills": ["SQL"],
        "recommended_skills": ["Power BI", "Microsoft Excel"],
        "preferred_skills": ["Python"],
        "tools_and_technologies": ["Tableau"],
        "performance_expectations": ["Deliver accurate, reproducible analytical reports."],
        "career_growth": [],
        "company_overview": None,
        "benefits": [],
    })))
    req = JobDescriptionStructuredRequest.model_validate({
        "job_title": "Data Analyst",
        "skills": ["SQL"],
        "experience_min": 1,
        "experience_max": 3,
    })
    res = await svc.generate_structured_jd(req, None)
    assert res.company_overview is None
    assert "## About the Company" not in res.formatted_jd


@pytest.mark.asyncio
async def test_prompt_placeholder_leak_triggers_bounded_repair_and_succeeds():
    leaked = {
        "job_title": "Frontend Developer",
        "job_overview": "Join our engineering team in Hyderabad to build accessible interfaces.",
        "key_responsibilities": [
            "Build reusable UI components using HTML5 and CSS3.",
            "Collaborate with backend engineers on REST API integration.",
            "Write unit tests for interactive frontend flows.",
        ],
        "qualifications": ["0–1 years of experience; freshers welcome."],
        "required_skills": [],
        "recommended_skills": ["4-6 Complementary Role Skills", "All Required Skills Verbatim"],
        "preferred_skills": [],
        "tools_and_technologies": ["Git"],
        "performance_expectations": ["Deliver clean, accessible UI code."],
        "company_overview": None,
        "benefits": [],
    }
    clean = {**leaked, "recommended_skills": ["HTML5", "CSS3", "JavaScript", "TypeScript"]}
    svc = _fresh_service(AsyncMock(side_effect=[_llm_resp(leaked), _llm_resp(clean)]))
    req = JobDescriptionStructuredRequest.model_validate({
        "job_title": "Frontend Developer",
        "experience_min": 0,
        "experience_max": 1,
        "experience_level": "Fresher",
        "location": "Hyderabad",
    })
    res = await svc.generate_structured_jd(req, None)
    assert res.metadata["repair_attempts"] == 1
    assert "4-6 Complementary Role Skills" not in res.formatted_jd
    assert res.recommended_skills == ["HTML5", "CSS3", "JavaScript", "TypeScript"]
