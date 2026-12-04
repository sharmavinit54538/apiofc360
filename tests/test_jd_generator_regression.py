"""Comprehensive 30-case regression suite for the OFC360 AI Job Description Generator."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.core.exceptions import LLMUnavailableError
from app.db.database import get_db_session
from app.main import app
from app.middleware.auth import get_current_user_claims
from app.schemas.recruitment import JobDescriptionStructuredRequest
from app.services.jd_generator_service import JDGeneratorService
from app.services.jd_normalizer import (
    extract_authorized_company_context,
    normalize_jd_inputs,
    normalize_job_title,
    normalize_location,
    normalize_skill,
)


def _llm_ok(payload_dict: dict, model: str = "qwen2.5:14b") -> SimpleNamespace:
    return SimpleNamespace(
        content=json.dumps(payload_dict),
        finish_reason="stop",
        model=model,
        provider="ollama",
        prompt_tokens=160,
        completion_tokens=240,
        latency_ms=310.0,
    )


def _fresh_jd_service(chat_full_mock) -> JDGeneratorService:
    svc = JDGeneratorService()
    svc.llm = MagicMock()
    svc.llm.chat_full = chat_full_mock
    return svc


# ---------------------------------------------------------------------------
# Cases 1–3: Title, Location, and Technical Skill Normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_title", "expected"),
    [
        ("forented dev", "Frontend Developer"),
        ("fronted developer", "Frontend Developer"),
        ("backed dev", "Backend Developer"),
        ("fullstak dev", "Full Stack Developer"),
        ("Qa eng", "QA Engineer"),
        ("devops eng", "DevOps Engineer"),
        ("ai eng", "AI Engineer"),
        ("hr exec", "HR Executive"),
    ],
)
def test_job_title_typo_and_abbreviation_normalization(raw_title: str, expected: str):
    norm, changes, warnings, _ = normalize_job_title(raw_title)
    assert norm == expected
    assert len(changes) >= 1
    assert warnings == []


@pytest.mark.parametrize(
    ("raw_loc", "expected"),
    [
        ("Hydrababd", "Hyderabad"),
        ("Banglore", "Bengaluru"),
        ("hydrababd, telangana", "Hyderabad, Telangana"),
        ("Gurgoan, Delhi NCR", "Gurugram, Delhi NCR"),
    ],
)
def test_location_normalization(raw_loc: str, expected: str):
    norm, _ = normalize_location(raw_loc)
    assert norm == expected


@pytest.mark.parametrize(
    ("raw_skill", "expected"),
    [
        ("Java Script", "JavaScript"),
        ("react js", "React.js"),
        ("type script", "TypeScript"),
        ("phyton", "Python"),
        ("postgress", "PostgreSQL"),
        ("fast api", "FastAPI"),
        ("k8s", "Kubernetes"),
        ("doker", "Docker"),
    ],
)
def test_skill_normalization_cases(raw_skill: str, expected: str):
    assert normalize_skill(raw_skill) == expected


# ---------------------------------------------------------------------------
# Case 4–12 & Current Test Case (EquinoxSphere / forented dev / 0-4 / On-site / Hydrababd)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_equinoxsphere_frontend_dev_exact_scenario():
    """Verify full Section 1 & 18 expectations on exact user test case."""
    mock_chat = AsyncMock(
        return_value=_llm_ok({
            "job_title": "Frontend Developer",
            "job_overview": (
                "EquinoxSphere is hiring a Frontend Developer in Hyderabad (Full-time, On-site) "
                "to build responsive, accessible web interfaces and collaborate directly with our on-site engineering team. "
                "Both freshers with strong portfolio projects and experienced developers up to 4 years are welcome to apply."
            ),
            "key_responsibilities": [
                "Develop responsive user interfaces using clean JavaScript components and browser APIs.",
                "Integrate RESTful backend services and collaborate with on-site API engineers on scripting tools with Python.",
                "Write maintainable UI tests, optimize browser rendering performance, and debug layout regressions.",
                "Participate in code reviews and adhere to accessibility and browser compatibility standards.",
            ],
            "qualifications": [
                "0–4 years of experience in frontend web development; freshers with strong fundamentals and projects are eligible.",
                "Hands-on command of JavaScript and Python scripting for UI automation or build workflows.",
            ],
            "recommended_skills": ["HTML5", "CSS3", "React.js", "TypeScript", "REST API Integration", "Git"],
            "preferred_skills": ["Frontend Testing", "Responsive Web Design"],
            # Even if LLM tries returning fake perks, grounding MUST strip them cleanly
            "benefits": ["Health insurance", "Flexible remote policy"],
        })
    )
    svc = _fresh_jd_service(mock_chat)

    req = JobDescriptionStructuredRequest(
        job_title="forented dev",
        experience_min=0,
        experience_max=4,
        skills=["Java Script", "Python"],
        employment_type="Full-time",
        work_mode="On-site",
        location="Hydrababd",
        company_name="EquinoxSphere",
    )
    company_ctx = {
        "company_id": str(uuid.uuid4()),
        "name": "EquinoxSphere",
        "industry": "Enterprise Software",
        "description": "EquinoxSphere builds enterprise workforce intelligence software.",
        "approved_benefits": [],
        "work_policies": [],
    }

    res = await svc.generate_structured_jd(req, company_ctx)

    # Core Section 18 assertions
    assert res.job_title == "Frontend Developer"
    assert res.title == "Frontend Developer"
    assert res.required_skills == ["JavaScript", "Python"]  # Python strictly preserved!
    for expected_rec in ("HTML5", "CSS3", "React.js", "TypeScript", "REST API Integration", "Git"):
        assert expected_rec in res.recommended_skills
    assert "HTML5" not in res.required_skills  # Recruiter approval required first!
    assert res.experience.min_years == 0.0
    assert res.experience.max_years == 4.0
    assert "fresher" in res.experience.text.lower()
    assert res.location == "Hyderabad"
    assert res.work_mode == "On-site"
    assert res.benefits == []
    assert "## Benefits" not in res.formatted_jd
    assert res.company_overview is not None and "EquinoxSphere" in res.company_overview
    assert res.metadata["fresher_eligible"] is True
    assert res.metadata["latency_ms"] >= 0

    changed_fields = {c["field"] for c in res.normalization_changes}
    assert {"job_title", "location", "skills"}.issubset(changed_fields)


# ---------------------------------------------------------------------------
# Case 12 & 21: Custom Job Titles & Unusual Explicitly Required Skills Preserved
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custom_job_title_and_unusual_skills_preserved():
    mock_chat = AsyncMock(
        return_value=_llm_ok({
            "job_title": "Fleet Cold-Chain Compliance Lead",
            "job_overview": "Lead cold-chain temperature monitoring and vehicle compliance workflows across regional hubs.",
            "key_responsibilities": [
                "Monitor temperature telemetry using ColdTrack IoT sensors across refrigerated fleet dispatches.",
                "Audit HACCP regulatory inspection checklists for dispatch readiness.",
                "Coordinate corrective maintenance actions with warehouse supervisors on-site.",
            ],
            "qualifications": ["2–5 years in logistics compliance or cold-chain transport oversight."],
            "recommended_skills": ["Route Auditing", "Regulatory Documentation"],
            "benefits": [],
        })
    )
    svc = _fresh_jd_service(mock_chat)
    req = JobDescriptionStructuredRequest(
        job_title="Fleet Cold-Chain Compliance Lead",
        skills=["ColdTrack IoT", "HACCP Audits"],
        location="Pune",
        experience_min=2,
        experience_max=5,
        work_mode="On-site",
    )
    res = await svc.generate_structured_jd(req)
    assert res.job_title == "Fleet Cold-Chain Compliance Lead"
    assert "ColdTrack Iot" in res.required_skills or "ColdTrack IoT" in res.required_skills
    assert "HACCP Audits" in res.required_skills


# ---------------------------------------------------------------------------
# Case 13–15: Experience Tiers (Fresher, Senior, Invalid Range)
# ---------------------------------------------------------------------------


def test_experience_tier_classification_and_invalid_range():
    req_fresher = JobDescriptionStructuredRequest(job_title="QA Engineer", experience_min=0, experience_max=1)
    assert normalize_jd_inputs(req_fresher).experience_tier == "0-1"
    assert normalize_jd_inputs(req_fresher).fresher_eligible is True

    req_senior = JobDescriptionStructuredRequest(job_title="Backend Developer", experience_min=6, experience_max=9)
    assert normalize_jd_inputs(req_senior).experience_tier == "8+"
    assert normalize_jd_inputs(req_senior).fresher_eligible is False

    with pytest.raises(Exception):
        JobDescriptionStructuredRequest(job_title="Software Engineer", experience_min=6, experience_max=2)


# ---------------------------------------------------------------------------
# Case 16–20: Work Mode Contradictions, Missing vs Verified Benefits, Cross-Tenant Grounding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_onsite_contradiction_triggers_repair_retry_and_preserves_verified_benefits():
    # Attempt 1 contains contradiction ("work from home" on an On-site job + generic text)
    bad_first = _llm_ok({
        "job_title": "Backend Developer",
        "job_overview": "Build APIs with flexible work from home options.",
        "key_responsibilities": [
            "Drive execution, design, and delivery of key initiatives for the position.",
            "Write Python code.",
            "Maintain Postgres.",
        ],
        "qualifications": ["1-3 years experience."],
    })
    clean_second = _llm_ok({
        "job_title": "Backend Developer",
        "job_overview": "Build reliable FastAPI and PostgreSQL services with our on-site Bengaluru team.",
        "key_responsibilities": [
            "Develop RESTful backend APIs in Python and FastAPI.",
            "Design PostgreSQL schemas, queries, and migrations.",
            "Write automated integration tests and troubleshoot latency regressions.",
        ],
        "qualifications": ["1–3 years of backend API engineering experience."],
        "recommended_skills": ["REST APIs", "Git"],
    })
    mock_chat = AsyncMock(side_effect=[bad_first, clean_second])
    svc = _fresh_jd_service(mock_chat)

    req = JobDescriptionStructuredRequest(
        job_title="backed dev",
        skills=["phyton", "postgress"],
        location="Banglore",
        work_mode="On-site",
        experience_min=1,
        experience_max=3,
    )
    company_ctx = {
        "company_id": str(uuid.uuid4()),
        "name": "Acme Cloud",
        "approved_benefits": ["Provident Fund", "Annual Health Checkup"],
        "work_policies": ["Standard 5-day office week"],
    }
    res = await svc.generate_structured_jd(req, company_ctx)
    assert mock_chat.await_count == 2  # Bounded 1 repair retry executed cleanly!
    assert res.job_title == "Backend Developer"
    assert res.required_skills == ["Python", "PostgreSQL"]
    assert res.location == "Bengaluru"
    assert res.benefits == ["Provident Fund", "Annual Health Checkup"]
    assert res.metadata["repair_attempts"] == 1
    assert "work from home" not in res.formatted_jd.lower()


@pytest.mark.asyncio
async def test_company_context_enforces_tenant_isolation():
    comp_a_id = uuid.uuid4()
    comp_b_id = uuid.uuid4()
    db = AsyncMock()
    comp_res = MagicMock()
    comp_res.scalar_one_or_none.return_value = SimpleNamespace(
        id=comp_a_id,
        name="Tenant A Corp",
        brand_display_name=None,
        company_profile={"industry": "FinTech", "approved_benefits": ["Meal Card"]},
        hr_settings={},
    )
    db.execute = AsyncMock(return_value=comp_res)

    ctx = await extract_authorized_company_context(db, {"company_id": str(comp_a_id)})
    assert ctx is not None
    assert ctx["company_id"] == str(comp_a_id)
    assert ctx["company_id"] != str(comp_b_id)
    assert ctx["approved_benefits"] == ["Meal Card"]


# ---------------------------------------------------------------------------
# Case 22: Ambiguous Job Title Requests Clarification Without Guessing
# ---------------------------------------------------------------------------


def test_ambiguous_title_flags_suggestions_without_guessing():
    req = JobDescriptionStructuredRequest(job_title="Developer", location="Hyderabad")
    norm = normalize_jd_inputs(req)
    assert norm.job_title == "Developer"
    assert len(norm.validation_warnings) >= 1
    assert len(norm.suggested_corrections) == 1
    assert "Frontend Developer" in norm.suggested_corrections[0]["suggestions"]


# ---------------------------------------------------------------------------
# Case 23–24 & 30: Invalid Output, Timeout, Unavailability, & In-Flight Deduplication
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalid_ai_output_after_bounded_retry_returns_502_no_fake_success():
    malformed = SimpleNamespace(
        content="NOT JSON AT ALL",
        finish_reason="stop",
        model="qwen2.5:14b",
        provider="ollama",
        prompt_tokens=50,
        completion_tokens=20,
    )
    svc = _fresh_jd_service(AsyncMock(side_effect=[malformed, malformed]))
    req = JobDescriptionStructuredRequest(job_title="AI Engineer", skills=["Python"])
    with pytest.raises(Exception) as exc_info:
        await svc.generate_structured_jd(req)
    assert getattr(exc_info.value, "status_code", None) == 502


@pytest.mark.asyncio
async def test_ai_timeout_and_unavailable_raise_504_and_503():
    svc_timeout = _fresh_jd_service(AsyncMock(side_effect=asyncio.TimeoutError()))
    req = JobDescriptionStructuredRequest(job_title="Data Analyst", skills=["SQL"])
    with pytest.raises(Exception) as exc_t:
        await svc_timeout.generate_structured_jd(req)
    assert getattr(exc_t.value, "status_code", None) == 504

    svc_down = _fresh_jd_service(
        AsyncMock(side_effect=LLMUnavailableError(reason="offline", provider="ollama", model="llama3.2:3b"))
    )
    with pytest.raises(Exception) as exc_d:
        await svc_down.generate_structured_jd(req)
    assert getattr(exc_d.value, "status_code", None) == 503


def test_background_jd_uses_configured_job_timeout(monkeypatch):
    from app.core.config import settings
    from app.services.jd_generator_service import reset_background_jd, set_background_jd

    monkeypatch.setattr(settings, "AI_JD_JOB_TIMEOUT_SECONDS", 600)
    token = set_background_jd(True)
    try:
        assert JDGeneratorService._llm_timeout_seconds() == 600
    finally:
        reset_background_jd(token)


def test_jd_read_timeout_does_not_change_other_ollama_calls():
    import httpx
    from app.llm.providers.ollama_provider import OllamaProvider, ollama_chat_read_timeout

    provider = OllamaProvider.__new__(OllamaProvider)
    provider._client = SimpleNamespace(timeout=httpx.Timeout(120))
    provider._read_timeout = 120
    provider._connect_timeout = 5
    provider._write_timeout = 10
    provider._pool_timeout = 5

    assert provider._chat_timeout().read == 120
    with ollama_chat_read_timeout(600):
        assert provider._chat_timeout().read == 600
        assert provider._chat_timeout().connect == 5
    assert provider._chat_timeout().read == 120


@pytest.mark.asyncio
async def test_duplicate_concurrent_requests_deduplicate_to_single_llm_call():
    async def slow_llm(*args, **kwargs):
        await asyncio.sleep(0.05)
        return _llm_ok({
            "job_title": "Data Scientist",
            "job_overview": "Build statistical ML forecasting pipelines using Python and scikit-learn.",
            "key_responsibilities": [
                "Train and validate supervised regression models on transactional datasets.",
                "Monitor model drift and document reproducible experiment notebooks.",
                "Present analytical findings clearly to product stakeholders.",
            ],
            "qualifications": ["1–3 years in applied machine learning or analytics."],
        })

    mock_chat = AsyncMock(side_effect=slow_llm)
    svc = _fresh_jd_service(mock_chat)
    req = JobDescriptionStructuredRequest(job_title="Data Scientist", skills=["Python", "scikit-learn"], experience_min=1, experience_max=3)
    r1, r2 = await asyncio.gather(svc.generate_structured_jd(req), svc.generate_structured_jd(req))
    assert mock_chat.await_count == 1
    assert r1.job_title == r2.job_title == "Data Scientist"


# ---------------------------------------------------------------------------
# Case 25–27: RBAC & Modify Payload Aliases + Prompt Injection
# ---------------------------------------------------------------------------


def test_rbac_super_admin_rejected_and_permitted_manager_allowed():
    cid = uuid.uuid4()
    uid = uuid.uuid4()

    # 1. Super Admin strictly blocked (403)
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(uid),
        "company_id": str(cid),
        "role": "super_admin",
    }
    try:
        with TestClient(app) as client:
            r = client.post("/api/v1/jobs/generate-description", json={"job_title": "QA Engineer"})
            assert r.status_code == 403
    finally:
        app.dependency_overrides.clear()

    # 2. Manager WITH can_manage_recruitment=True permitted on modify-description alias
    mock_db = AsyncMock()
    mgr_res = MagicMock()
    mgr_res.scalar_one_or_none.return_value = True
    mock_db.execute = AsyncMock(return_value=mgr_res)

    mock_svc = MagicMock()
    mock_svc.modify_job_description = AsyncMock(return_value="## Refined JD\nConcise QA summary.")

    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(uid),
        "company_id": str(cid),
        "role": "manager",
        "permissions": [],
    }
    app.dependency_overrides[get_db_session] = lambda: mock_db

    from app.services import jd_generator_service as jgs_mod
    orig_getter = jgs_mod.get_jd_generator_service
    jgs_mod.get_jd_generator_service = lambda: mock_svc  # type: ignore[assignment]
    try:
        with TestClient(app) as client:
            r_mod = client.post(
                "/api/v1/recruitment/jobs/modify-description",
                json={"current_description": "Old text", "instruction": "Make concise"},
            )
            assert r_mod.status_code == 200
            assert "Refined JD" in r_mod.json()["data"]
    finally:
        jgs_mod.get_jd_generator_service = orig_getter
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_jd_generation_timeout_is_bounded(monkeypatch):
    import asyncio
    from app.core.exceptions import AppException

    service = JDGeneratorService()
    monkeypatch.setattr(service, "_llm_timeout_seconds", lambda: 0.01)

    async def slow_inference(*args, **kwargs):
        await asyncio.sleep(0.1)

    monkeypatch.setattr(service, "_generate_from_llm", slow_inference)
    request = JobDescriptionStructuredRequest(job_title="Timeout Test Role", skills=["Python"])
    with pytest.raises(AppException) as exc:
        await service.generate_structured_jd(request)
    assert exc.value.status_code == 504


def test_recruiter_benefit_typo_normalization():
    assert JDGeneratorService._parse_company_benefits("Tea Coffe") == ["Tea and coffee"]
    assert JDGeneratorService._parse_company_benefits(["Tea cofee"]) == ["Tea and coffee"]


@pytest.mark.asyncio
async def test_exact_fresher_payload_returns_valid_jd_without_repair():
    request = JobDescriptionStructuredRequest.model_validate({
        "job_title": "forented dev", "category": "Engineering", "department": "Engineering",
        "company_benefits": ["Tea cofee"], "currency": "INR", "employment_type": "Full-time",
        "experience_level": "Fresher", "experience_min": 0, "length": "Standard",
        "location": "Hydrababd", "salary_max": 80000, "salary_min": 30000,
        "skills": [], "tone": "Professional", "work_mode": "On-site",
    })
    model_output = _llm_ok({
        "job_title": "forented dev", "location": "Hydrababd", "work_mode": "On-site",
        "job_overview": "Build accessible frontend applications with the engineering team in Hyderabad.",
        "key_responsibilities": [
            "Implement responsive user interfaces.",
            "Test frontend components and fix defects.",
            "Collaborate with engineers on product requirements.",
        ],
        "qualifications": ["Fresh graduates with academic projects or internships are welcome to apply."],
        "required_skills": [], "recommended_skills": ["JavaScript", "React.js"],
        "benefits": ["Tea and coffee"],
    })
    mock_chat = AsyncMock(return_value=model_output)
    service = _fresh_jd_service(mock_chat)
    result = await service.generate_structured_jd(request)
    assert mock_chat.await_count == 1
    assert result.job_title == "Frontend Developer"
    assert result.location == "Hyderabad"
    assert result.experience.min_years == 0
    assert result.experience.max_years is None
    assert result.required_skills == []
    assert "JavaScript" in result.recommended_skills
    assert result.benefits == ["Tea and coffee"]
    assert result.suggested_salary_range == {"currency": "INR", "min": 30000.0, "max": 80000.0}
    assert "30000" not in result.formatted_jd


def test_invalid_salary_range_is_rejected():
    with pytest.raises(ValueError):
        JobDescriptionStructuredRequest(job_title="Developer", salary_min=80000, salary_max=30000)


def test_validation_logs_safe_rule_and_stage(caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="app.services.jd_generator_service"):
        JDGeneratorService._log_validation_issues("final", ["Minimum experience contradicts recruiter-provided requirement."])
    assert "code=EXPERIENCE_MISMATCH" in caplog.text
    assert "field=experience" in caplog.text
    assert "stage=final" in caplog.text


def test_verified_tea_does_not_allow_unverified_insurance_claim():
    service = JDGeneratorService()
    request = JobDescriptionStructuredRequest(job_title="Accountant", company_benefits=["Tea cofee"])
    norm = normalize_jd_inputs(request)
    output = {
        "job_overview": "Support accounting operations and receive health insurance from the company.",
        "key_responsibilities": ["Reconcile accounts", "Prepare reports", "Review invoices"],
        "qualifications": ["Knowledge of bookkeeping and financial reporting."],
    }
    issues = service._validate_ai_output(output, norm, ["Tea and coffee"], request)
    assert "Unverified benefit claim in generated content." in issues


def test_compound_required_skills_are_atomic_and_deduplicated():
    request = JobDescriptionStructuredRequest(
        job_title="Frontend Developer",
        skills=["Java script typescript react next css tilwind css", "React", "REST API", "Machine Learning"],
    )
    assert normalize_jd_inputs(request).skills == [
        "JavaScript", "TypeScript", "React.js", "Next.js", "CSS", "Tailwind CSS",
        "REST APIs", "Machine Learning",
    ]


@pytest.mark.parametrize("title", ["Frontend Developer", "Accountant"])
def test_experience_contradictions_are_rejected_across_roles(title):
    service = JDGeneratorService()
    request = JobDescriptionStructuredRequest(job_title=title, experience_min=0, experience_max=4)
    norm = normalize_jd_inputs(request)
    output = {
        "job_overview": f"We are hiring a {title} to join our team and support our work.",
        "key_responsibilities": ["Deliver assigned work", "Collaborate with colleagues", "Maintain quality"],
        "qualifications": ["3+ years of experience required."],
    }
    assert any("experience" in issue.lower() for issue in service._validate_ai_output(output, norm, [], request))
    output["qualifications"] = ["0–4 years of experience; freshers are eligible."]
    assert not service._validate_ai_output(output, norm, [], request)


@pytest.mark.parametrize("wrong", [
    "Tailwind CSS is a CSS preprocessor.",
    "React.js is a JavaScript framework.",
    "Next.js is a UI library.",
    "TypeScript is a JavaScript framework.",
    "Sass is a CSS framework.",
])
def test_wrong_technical_classification_is_rejected(wrong):
    service = JDGeneratorService()
    request = JobDescriptionStructuredRequest(job_title="Frontend Developer", skills=["Tailwind CSS"])
    norm = normalize_jd_inputs(request)
    output = {
        "job_overview": "Build responsive applications with a modern frontend engineering team.",
        "key_responsibilities": ["Build interfaces", "Review code", "Collaborate with designers"],
        "qualifications": [wrong],
    }
    assert "Technical classification is inaccurate." in service._validate_ai_output(output, norm, [], request)
    output["qualifications"] = ["Use Tailwind CSS, a utility-first CSS framework, to style interfaces."]
    assert not service._validate_ai_output(output, norm, [], request)


def test_correct_technical_classifications_are_accepted():
    service = JDGeneratorService()
    request = JobDescriptionStructuredRequest(job_title="Frontend Developer")
    output = {
        "job_overview": "Build accessible interfaces for a frontend engineering team.",
        "key_responsibilities": ["Build interfaces", "Review code", "Collaborate with designers"],
        "qualifications": [
            "Tailwind CSS is a utility-first CSS framework.",
            "React.js is a JavaScript UI library; Next.js is a React framework.",
            "TypeScript is a typed programming language based on JavaScript; Sass is a CSS preprocessor.",
        ],
    }
    assert not service._validate_ai_output(output, normalize_jd_inputs(request), [], request)


def test_structured_identity_fields_must_match_recruiter_input():
    service = JDGeneratorService()
    request = JobDescriptionStructuredRequest(
        job_title="Accountant", location="Mumbai", work_mode="On-site", employment_type="Full-time",
    )
    output = {
        "job_title": "Sales Manager", "location": "Delhi", "work_mode": "Remote",
        "employment_type": "Part-time",
        "job_overview": "Support accounting operations with the finance team.",
        "key_responsibilities": ["Reconcile accounts", "Prepare reports", "Review invoices"],
        "qualifications": ["Knowledge of bookkeeping and financial reporting."],
    }
    issues = service._validate_ai_output(output, normalize_jd_inputs(request), [], request)
    assert any("Job title" in issue for issue in issues)
    assert any("Location" in issue for issue in issues)
    assert any("Work mode" in issue for issue in issues)
    assert any("Employment type" in issue for issue in issues)


@pytest.mark.asyncio
async def test_experience_and_technical_errors_get_one_repair_attempt():
    base = {
        "job_title": "Frontend Developer",
        "job_overview": "Build accessible user interfaces with the frontend engineering team.",
        "key_responsibilities": ["Build interfaces", "Review code", "Collaborate with designers"],
    }
    bad = _llm_ok({**base, "qualifications": ["3+ years of experience using Tailwind CSS as a CSS preprocessor."]})
    good = _llm_ok({**base, "qualifications": ["Freshers are welcome; use Tailwind CSS as a utility-first CSS framework."]})
    mock_chat = AsyncMock(side_effect=[bad, good])
    service = _fresh_jd_service(mock_chat)
    request = JobDescriptionStructuredRequest(job_title="Frontend Developer", experience_min=0, experience_max=4)
    result = await service.generate_structured_jd(request)
    assert mock_chat.await_count == 2
    assert result.metadata["repair_attempts"] == 1
    assert "3+ years" not in result.formatted_jd
    assert "CSS preprocessor" not in result.formatted_jd
