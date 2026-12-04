"""Comprehensive tests for Universal Jobs, AI JD Generator, QR Publishing, Public Apply & Referrals."""

from __future__ import annotations

import io
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import UploadFile

from app.db.database import get_db_session
from app.main import app
from app.middleware.auth import get_current_user_claims
from app.schemas.recruitment import (
    ApplicationCreate,
    CareerPortalJobDetail,
    EmployeeReferralSubmitRequest,
    JobCreate,
    JobDescriptionStructuredRequest,
)
from app.services.jd_generator_service import JDGeneratorService
from app.services.recruitment_service import (
    RecruitmentService,
    get_recruitment_service,
    resolve_public_frontend_base,
)


def _mock_db_session() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    return db


def _make_job_obj(
    *,
    job_id: uuid.UUID | None = None,
    company_id: uuid.UUID | None = None,
    title: str = "Accountant",
    category: str = "Finance & Accounting",
    department: str = "Finance",
    location: str = "Mumbai, India",
    employment_type: str = "Full-time",
    work_mode: str = "On-site",
    currency: str = "INR",
    status_val: str = "PUBLISHED",
    salary_visible: bool = False,
    min_salary: Decimal | None = Decimal("400000"),
    max_salary: Decimal | None = Decimal("600000"),
    deadline: date | None = None,
    referral_enabled: bool = True,
    referral_bonus: Decimal | None = Decimal("15000"),
    referral_deadline: date | None = None,
    form_config: dict | None = None,
):
    jid = job_id or uuid.uuid4()
    cid = company_id or uuid.uuid4()
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=jid,
        company_id=cid,
        title=title,
        slug=f"{title.lower().replace(' ', '-')}-{str(jid)[:8]}",
        category=category,
        department=department,
        designation=title,
        employment_type=employment_type,
        work_mode=work_mode,
        currency=currency,
        experience_level="Mid-Level",
        experience_required="2 - 4 years",
        min_experience=2,
        max_experience=4,
        salary_visible=salary_visible,
        min_salary=min_salary,
        max_salary=max_salary,
        vacancies=2,
        location=location,
        job_description="Role summary",
        responsibilities="Core duties",
        requirements="Core qualifications",
        benefits=None,
        status=status_val,
        application_deadline=deadline,
        referral_enabled=referral_enabled,
        referral_bonus_amount=referral_bonus,
        referral_deadline=referral_deadline,
        referral_eligibility="Permanent Employees",
        referral_instructions="Submit candidate via referral portal",
        application_form_config=form_config
        or {"skills": "optional", "linkedin": "optional", "cover_letter": "optional", "current_location": "required"},
        created_by=uuid.uuid4(),
        hiring_manager_id=None,
        is_deleted=False,
        created_at=now,
        updated_at=now,
        skills=[],
        rounds=[],
    )


# ---------------------------------------------------------------------------
# 1. Universal Job Description Generation (Tech & Non-Tech, No Hallucinations)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "category", "expected_keywords", "forbidden_keywords"),
    [
        (
            "Accountant",
            "Finance & Accounting",
            ["financial", "bookkeeping", "gst"],
            ["kubernetes", "ci/cd", "microservices"],
        ),
        (
            "Sales Executive",
            "Sales",
            ["sales", "client"],
            ["kubernetes", "microservices", "ci/cd"],
        ),
        (
            "HR Executive",
            "Human Resources",
            ["hr", "recruitment", "onboarding"],
            ["kubernetes", "ci/cd", "microservices"],
        ),
        (
            "Delivery Executive",
            "Logistics & Delivery",
            ["delivery", "route"],
            ["kubernetes", "react", "typescript"],
        ),
        (
            "Office Assistant",
            "Administration",
            ["office", "administrative"],
            ["kubernetes", "microservices", "ci/cd"],
        ),
        (
            "Software Engineer",
            "Information Technology",
            ["software", "architecture"],
            [],
        ),
        (
            "QA Engineer",
            "Engineering",
            ["quality", "test"],
            [],
        ),
    ],
)
@pytest.mark.asyncio
async def test_universal_jd_role_fidelity_and_no_invented_benefits(
    title: str,
    category: str,
    expected_keywords: list[str],
    forbidden_keywords: list[str],
):
    svc = JDGeneratorService()
    payload = JobDescriptionStructuredRequest(
        job_title=title,
        category=category,
        employment_type="Full-time",
        work_mode="On-site",
        skills=[],
        benefits=None,
    )
    role_json_map = {
        "Accountant": {
            "job_title": "Accountant",
            "job_overview": "Manage statutory financial reporting, bookkeeping, and GST filings cleanly on-site.",
            "key_responsibilities": [
                "Prepare monthly financial statements and general ledger reconciliations.",
                "File timely GST returns and coordinate statutory bookkeeping compliance.",
                "Verify vendor invoices, expense vouchers, and bank reconciliations.",
            ],
            "qualifications": ["B.Com or equivalent accounting degree with strong bookkeeping skills."],
            "recommended_skills": ["Tally ERP", "GST Compliance", "Microsoft Excel"],
            "benefits": ["Health insurance"],  # Deliberately injected to prove anti-hallucination strips it
        },
        "Sales Executive": {
            "job_title": "Sales Executive",
            "job_overview": "Drive new client acquisition and manage regional sales pipeline on-site.",
            "key_responsibilities": [
                "Identify prospective B2B/B2C clients and conduct product demonstrations.",
                "Achieve monthly sales targets through consultative account follow-ups.",
                "Maintain CRM pipeline records and coordinate client onboarding handoffs.",
            ],
            "qualifications": ["Strong communication, client acquisition, and negotiation skills."],
            "recommended_skills": ["CRM", "Negotiation"],
            "benefits": [],
        },
        "HR Executive": {
            "job_title": "HR Executive",
            "job_overview": "Manage employee onboarding, HR operations, and recruitment coordination on-site.",
            "key_responsibilities": [
                "Coordinate end-to-end recruitment scheduling and candidate communication.",
                "Lead new-hire onboarding documentation and HRMS records maintenance.",
                "Support employee engagement and HR policy administration.",
            ],
            "qualifications": ["Degree in HR or Business with understanding of HR onboarding workflows."],
            "recommended_skills": ["Recruitment", "HRMS"],
            "benefits": [],
        },
        "Delivery Executive": {
            "job_title": "Delivery Executive",
            "job_overview": "Ensure accurate route planning and timely last-mile delivery of shipments on-site.",
            "key_responsibilities": [
                "Plan daily delivery routes and verify customer order manifests prior to dispatch.",
                "Ensure timely doorstep delivery and collect proof-of-delivery confirmations.",
                "Coordinate with hub operations regarding damaged or rescheduled parcels.",
            ],
            "qualifications": ["Valid driving license and familiarity with local city route maps."],
            "recommended_skills": ["Route Planning", "Time Management"],
            "benefits": [],
        },
        "Office Assistant": {
            "job_title": "Office Assistant",
            "job_overview": "Coordinate daily administrative tasks, front-desk reception, and office logistics on-site.",
            "key_responsibilities": [
                "Manage office administrative schedules, courier logs, and visitor coordination.",
                "Maintain stationery inventory, vendor bills, and internal filing systems.",
                "Assist department teams with meeting room setup and administrative documentation.",
            ],
            "qualifications": ["High school diploma or bachelor's degree with office coordination skills."],
            "recommended_skills": ["Office Administration", "Microsoft Excel"],
            "benefits": [],
        },
        "Software Engineer": {
            "job_title": "Software Engineer",
            "job_overview": "Design, develop, and maintain reliable software architecture and backend services on-site.",
            "key_responsibilities": [
                "Implement modular application architecture and maintainable API endpoints.",
                "Write unit and integration tests and participate in peer code reviews.",
                "Troubleshoot production issues and optimize system performance.",
            ],
            "qualifications": ["Bachelor's degree in CS/IT or equivalent software development skills."],
            "recommended_skills": ["Python", "SQL", "Git"],
            "benefits": [],
        },
        "QA Engineer": {
            "job_title": "QA Engineer",
            "job_overview": "Ensure software quality across web and API surfaces through structured manual and automated tests on-site.",
            "key_responsibilities": [
                "Design clear test plans, test cases, and regression suites for upcoming releases.",
                "Execute API and UI test automation and log actionable defect reports.",
                "Collaborate with developers during triage to verify bug fixes reliably.",
            ],
            "qualifications": ["Strong quality assurance fundamentals and experience with test tooling."],
            "recommended_skills": ["Manual Testing", "API Testing", "Playwright"],
            "benefits": [],
        },
    }
    mock_resp = SimpleNamespace(
        content=json.dumps(role_json_map[title]),
        finish_reason="stop",
        model="qwen2.5:14b",
        provider="ollama",
        prompt_tokens=180,
        completion_tokens=220,
        latency_ms=420.0,
    )
    svc.llm = MagicMock()
    svc.llm.chat_full = AsyncMock(return_value=mock_resp)
    res = await svc.generate_structured_jd(payload)

    combined = f"{res.summary}\n{res.about_role}\n{res.responsibilities}\n{res.formatted_jd}".lower()
    assert any(kw in combined for kw in expected_keywords), f"Expected one of {expected_keywords} in {title} JD"
    for bad in forbidden_keywords:
        assert bad not in combined, f"Unexpected tech jargon '{bad}' in {title} JD"
    assert res.benefits in (None, [])
    assert "## benefits" not in res.formatted_jd.lower()


def test_job_create_accepts_universal_categories_and_modes():
    job = JobCreate(
        title="Field Delivery Coordinator",
        category="Logistics & Delivery",
        department="Operations",
        employment_type="Contract",
        work_mode="Field-based",
        location="Delhi NCR",
        vacancies=5,
        currency="INR",
        job_description="Manage daily field delivery coordination and dispatch schedules.",
        salary_visible=True,
        min_salary=Decimal("240000"),
        max_salary=Decimal("320000"),
        referral_enabled=True,
        referral_bonus_amount=Decimal("5000"),
        referral_eligibility="All employees",
        application_form_config={"skills": "optional", "linkedin": "optional", "cover_letter": "optional"},
    )
    assert job.work_mode == "Field-based"
    assert job.employment_type == "CONTRACT"
    assert job.category == "Logistics & Delivery"
    assert job.salary_visible is True
    assert job.referral_enabled is True


# ---------------------------------------------------------------------------
# 2. Public URL & QR Code Generation (Never Localhost, PNG + SVG)
# ---------------------------------------------------------------------------


def test_resolve_public_frontend_base_never_returns_localhost(monkeypatch):
    monkeypatch.setenv("PUBLIC_APP_URL", "http://localhost:8080")
    monkeypatch.delenv("VITE_PUBLIC_APP_URL", raising=False)
    assert resolve_public_frontend_base() == "https://www.ofc360.com"

    monkeypatch.setenv("PUBLIC_APP_URL", "https://ofc360.com/")
    assert resolve_public_frontend_base() == "https://www.ofc360.com"


def test_qr_endpoint_returns_real_public_url_png_and_svg():
    cid = uuid.uuid4()
    uid = uuid.uuid4()
    job = _make_job_obj(company_id=cid, title="Sales Executive", status_val="PUBLISHED")
    mock_svc = MagicMock()
    mock_svc.repo = MagicMock()
    mock_svc.repo.get_job_by_id = AsyncMock(return_value=job)
    mock_svc.get_or_create_sourcing_link = AsyncMock(
        return_value=("https://www.ofc360.com/jobs/apply/pub-sales-exec-ukey123", "pub-sales-exec-ukey123")
    )
    mock_db = _mock_db_session()

    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(uid),
        "company_id": str(cid),
        "role": "hr_admin",
        "email": "hr@acme.com",
    }
    app.dependency_overrides[get_recruitment_service] = lambda: mock_svc
    app.dependency_overrides[get_db_session] = lambda: mock_db

    try:
        with TestClient(app) as client:
            res = client.get(f"/api/v1/jobs/{job.id}/qr")
            assert res.status_code == 200
            body = res.json()
            assert body["unique_key"] == "pub-sales-exec-ukey123"
            assert body["apply_url"] == "https://www.ofc360.com/jobs/apply/pub-sales-exec-ukey123"
            assert "localhost" not in body["apply_url"].lower()
            assert body["qr_data_url"].startswith("data:image/png;base64,")
            assert "<svg" in body["qr_svg"]
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 3. Public Application Form Hardening (Salary Privacy, Expiry, Magic Bytes, 409)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_public_job_detail_hides_salary_when_not_disclosed():
    job_hidden = _make_job_obj(salary_visible=False, min_salary=Decimal("500000"), max_salary=Decimal("800000"))
    mock_session = _mock_db_session()
    comp_res = MagicMock()
    comp_res.scalar_one_or_none.return_value = SimpleNamespace(
        name="Acme Corp",
        brand_display_name=None,
        brand_logo_url=None,
        company_profile={},
    )
    mock_session.execute = AsyncMock(return_value=comp_res)

    svc = RecruitmentService(
        session=mock_session,
        repo=MagicMock(),
        auth_repo=MagicMock(),
        employee_repo=MagicMock(),
        email_service=MagicMock(),
    )
    detail = await svc._build_public_job_detail(job_hidden)
    assert isinstance(detail, CareerPortalJobDetail)
    assert detail.salary_visible is False
    assert detail.min_salary is None
    assert detail.max_salary is None
    assert detail.company_name == "Acme Corp"


@pytest.mark.asyncio
async def test_expired_and_closed_jobs_rejected():
    svc = RecruitmentService(
        session=_mock_db_session(),
        repo=MagicMock(),
        auth_repo=MagicMock(),
        employee_repo=MagicMock(),
        email_service=MagicMock(),
    )
    expired = _make_job_obj(status_val="PUBLISHED", deadline=date.today() - timedelta(days=1))
    with pytest.raises(Exception) as exc_exp:
        svc._ensure_job_accepting_applications(expired)
    assert getattr(exc_exp.value, "status_code", None) == 410

    draft = _make_job_obj(status_val="DRAFT")
    with pytest.raises(Exception) as exc_draft:
        svc._ensure_job_accepting_applications(draft)
    assert getattr(exc_draft.value, "status_code", None) == 404


@pytest.mark.asyncio
async def test_public_apply_rejects_spoofed_magic_bytes_and_duplicate_email():
    job = _make_job_obj(status_val="PUBLISHED", form_config={"skills": "optional", "linkedin": "optional"})
    payload = ApplicationCreate(
        full_name="Asha Verma",
        email="asha@example.com",
        phone="+919876543210",
        current_location="Pune",
        experience_years=Decimal("1.5"),
        declaration_checked=True,
    )
    svc = RecruitmentService(
        session=_mock_db_session(),
        repo=MagicMock(),
        auth_repo=MagicMock(),
        employee_repo=MagicMock(),
        email_service=MagicMock(),
    )

    # Case A: Duplicate application returns 409 Conflict
    svc.repo.get_application_by_job_and_email = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
    valid_pdf = UploadFile(filename="resume.pdf", file=io.BytesIO(b"%PDF-1.4\n%fake"))
    with pytest.raises(Exception) as exc_dup:
        await svc._submit_public_application(job, payload, valid_pdf)
    assert getattr(exc_dup.value, "status_code", None) == 409

    # Case B: Spoofed binary MZ disguised as .pdf returns 400
    svc.repo.get_application_by_job_and_email = AsyncMock(return_value=None)
    spoofed = UploadFile(filename="malware.pdf", file=io.BytesIO(b"MZ\x90\x00ThisIsAnExecutable"))
    with pytest.raises(Exception) as exc_bad:
        await svc._submit_public_application(job, payload, spoofed)
    assert getattr(exc_bad.value, "status_code", None) == 400


# ---------------------------------------------------------------------------
# 4. Employee Referral Self-Check, Opaque Link, and Pipeline Stage Sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_employee_referral_blocks_self_referral_and_duplicates():
    cid = uuid.uuid4()
    uid = uuid.uuid4()
    emp = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=uid,
        company_id=cid,
        personal_email="emp.personal@example.com",
        company_email="emp@acme.com",
        first_name="Ravi",
        last_name="Sharma",
    )
    job = _make_job_obj(company_id=cid, referral_enabled=True, status_val="PUBLISHED")
    repo = MagicMock()
    repo.get_job_by_id = AsyncMock(return_value=job)
    repo.get_referral_by_job_and_email = AsyncMock(return_value=None)
    repo.get_application_by_job_and_email = AsyncMock(return_value=None)

    mock_session = _mock_db_session()
    svc = RecruitmentService(
        session=mock_session,
        repo=repo,
        auth_repo=MagicMock(),
        employee_repo=MagicMock(),
        email_service=MagicMock(),
    )
    svc._resolve_employee_for_user = AsyncMock(return_value=emp)

    # Self-referral blocked
    self_req = EmployeeReferralSubmitRequest(
        job_id=job.id,
        candidate_name="Ravi Sharma",
        candidate_email="emp@acme.com",
        candidate_phone="+919876543210",
    )
    with pytest.raises(Exception) as exc_self:
        await svc.submit_employee_referral(uid, cid, self_req)
    assert getattr(exc_self.value, "status_code", None) == 400

    # Duplicate referral blocked (409)
    repo.get_referral_by_job_and_email = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
    dup_req = EmployeeReferralSubmitRequest(
        job_id=job.id,
        candidate_name="Neha Kapoor",
        candidate_email="neha@example.com",
        candidate_phone="+919811112222",
    )
    with pytest.raises(Exception) as exc_dup:
        await svc.submit_employee_referral(uid, cid, dup_req)
    assert getattr(exc_dup.value, "status_code", None) == 409


@pytest.mark.asyncio
async def test_referral_status_sync_on_application_hire_and_reject():
    ref = SimpleNamespace(status="SUBMITTED", bonus_eligible=True, reward_status="PENDING")
    mock_session = _mock_db_session()
    res = MagicMock()
    res.scalars.return_value.all.return_value = [ref]
    mock_session.execute = AsyncMock(return_value=res)

    svc = RecruitmentService(
        session=mock_session,
        repo=MagicMock(),
        auth_repo=MagicMock(),
        employee_repo=MagicMock(),
        email_service=MagicMock(),
    )
    app_row = SimpleNamespace(id=uuid.uuid4(), job_id=uuid.uuid4(), candidate_id=uuid.uuid4())
    await svc._sync_referrals_for_application(app_row, "HIRED")
    assert ref.status == "HIRED"
    assert ref.bonus_eligible is True
    assert ref.reward_status == "APPROVED"

    ref2 = SimpleNamespace(status="UNDER_REVIEW", bonus_eligible=True, reward_status="PENDING")
    res2 = MagicMock()
    res2.scalars.return_value.all.return_value = [ref2]
    mock_session.execute = AsyncMock(return_value=res2)
    await svc._sync_referrals_for_application(app_row, "REJECTED")
    assert ref2.status == "REJECTED"
    assert ref2.bonus_eligible is False
    assert ref2.reward_status == "VOIDED"


# ---------------------------------------------------------------------------
# 5. RBAC & Tenant Isolation
# ---------------------------------------------------------------------------


def test_rbac_blocks_super_admin_and_unpermitted_manager_but_allows_hr_admin():
    cid = uuid.uuid4()
    uid = uuid.uuid4()

    # 1) Super Admin blocked (403)
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(uid),
        "company_id": str(cid),
        "role": "super_admin",
    }
    try:
        with TestClient(app) as client:
            r = client.get("/api/v1/jobs")
            assert r.status_code == 403
            r_ref = client.get("/api/v1/referrals")
            assert r_ref.status_code == 403
    finally:
        app.dependency_overrides.clear()

    # 2) Manager without can_manage_recruitment blocked on POST /jobs (403)
    mock_db_denied = _mock_db_session()
    mgr_res = MagicMock()
    mgr_res.scalar_one_or_none.return_value = False
    mock_db_denied.execute = AsyncMock(return_value=mgr_res)
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(uid),
        "company_id": str(cid),
        "role": "manager",
        "permissions": [],
    }
    app.dependency_overrides[get_db_session] = lambda: mock_db_denied
    try:
        with TestClient(app) as client:
            r_mgr = client.post(
                "/api/v1/jobs",
                json={
                    "title": "HR Executive",
                    "department": "Human Resources",
                    "location": "Remote",
                    "job_description": "Manage HR ops",
                },
            )
            assert r_mgr.status_code == 403
    finally:
        app.dependency_overrides.clear()

    # 3) HR Admin permitted on POST /jobs
    job_created = _make_job_obj(company_id=cid, title="HR Executive", category="Human Resources", status_val="PUBLISHED")
    mock_svc = MagicMock()
    mock_svc.create_job = AsyncMock(
        return_value=SimpleNamespace(
            id=job_created.id,
            title=job_created.title,
            slug=job_created.slug,
            category=job_created.category,
            department=job_created.department,
            designation=job_created.designation,
            employment_type=job_created.employment_type,
            work_mode=job_created.work_mode,
            currency=job_created.currency,
            experience_level=job_created.experience_level,
            experience_required=job_created.experience_required,
            min_experience=job_created.min_experience,
            max_experience=job_created.max_experience,
            salary_visible=job_created.salary_visible,
            min_salary=job_created.min_salary,
            max_salary=job_created.max_salary,
            vacancies=job_created.vacancies,
            location=job_created.location,
            job_description=job_created.job_description,
            responsibilities=job_created.responsibilities,
            requirements=job_created.requirements,
            benefits=job_created.benefits,
            status=job_created.status,
            application_deadline=job_created.application_deadline,
            interview_process_description=None,
            referral_enabled=job_created.referral_enabled,
            referral_bonus_amount=job_created.referral_bonus_amount,
            referral_deadline=job_created.referral_deadline,
            referral_eligibility=job_created.referral_eligibility,
            referral_instructions=job_created.referral_instructions,
            application_form_config=job_created.application_form_config,
            public_url="https://www.ofc360.com/jobs/apply/pub-hr",
            unique_key="pub-hr",
            created_by=uid,
            hiring_manager_id=None,
            created_at=job_created.created_at,
            updated_at=job_created.updated_at,
            skills=[],
            rounds=[],
        )
    )
    app.dependency_overrides[get_current_user_claims] = lambda: {
        "sub": str(uid),
        "company_id": str(cid),
        "role": "hr_admin",
    }
    app.dependency_overrides[get_recruitment_service] = lambda: mock_svc
    app.dependency_overrides[get_db_session] = lambda: _mock_db_session()
    try:
        with TestClient(app) as client:
            r_hr = client.post(
                "/api/v1/jobs",
                json={
                    "title": "HR Executive",
                    "category": "Human Resources",
                    "department": "Human Resources",
                    "employment_type": "Full-time",
                    "work_mode": "Hybrid",
                    "location": "Bengaluru",
                    "vacancies": 1,
                    "currency": "INR",
                    "job_description": "Manage recruitment and onboarding workflows.",
                    "status": "PUBLISHED",
                },
            )
            assert r_hr.status_code == 201
            assert r_hr.json()["data"]["public_url"].startswith("https://www.ofc360.com/jobs/apply/")
    finally:
        app.dependency_overrides.clear()
