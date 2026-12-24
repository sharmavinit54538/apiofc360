"""Tests for Recruitment & ATS P0 blockers (/candidates, /jobs, /applications/{id}/offer, /recruitment/candidates)."""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.api.recruitment import get_pipeline_service  # noqa: E402
from app.core.rbac import require_recruitment_reader, require_recruitment_writer, require_tenant_admin  # noqa: E402
from app.main import app  # noqa: E402
from app.schemas.ai_resume import CandidateListItemSchema  # noqa: E402
from app.schemas.recruitment import CandidateCreate  # noqa: E402
from app.services.recruitment_service import RecruitmentService, get_recruitment_service  # noqa: E402


async def test_create_candidate_avoids_missing_greenlet_and_rolls_back_on_error():
    company_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    class _LazyBoomCandidate:
        def __init__(self):
            self.id = uuid.uuid4()
            self.company_id = company_id
            self.first_name = "John"
            self.last_name = "Doe"
            self.email = "john.doe@example.com"
            self.phone = "9876543210"
            self.location = "Hyderabad"
            self.summary = None
            self.skills = ["Python"]
            self.tags = None
            self.years_experience = Decimal("3.0")
            self.current_company = "Acme"
            self.current_role = "SDE"
            self.expected_salary = Decimal("1500000")
            self.notice_days = 30
            self.resume_path = None
            self.resume_name = None
            self.source = "DIRECT"
            self.is_talent_pool = False
            self.vendor_id = None
            self.created_at = now
            self.updated_at = now

        @property
        def applications(self):
            raise RuntimeError("MissingGreenlet: greenlet_spawn has not been called")

    mock_session = AsyncMock()
    mock_session.commit = AsyncMock()
    mock_session.rollback = AsyncMock()

    svc = RecruitmentService.__new__(RecruitmentService)
    svc.session = mock_session
    svc.repo = AsyncMock()
    svc.repo.create_candidate = AsyncMock(return_value=_LazyBoomCandidate())

    payload = CandidateCreate(
        first_name="John",
        last_name="Doe",
        email="john.doe@example.com",
        phone="9876543210",
        location="Hyderabad",
        company_id=company_id,
    )
    res = await svc.create_candidate(payload)
    assert res.first_name == "John"
    assert res.applications == []
    assert mock_session.commit.await_count == 1

    # Verify rollback on error before commit
    mock_session.commit.reset_mock()
    mock_session.rollback.reset_mock()
    svc.repo.create_candidate = AsyncMock(side_effect=RuntimeError("DB insert failed"))
    try:
        await svc.create_candidate(payload)
        assert False, "Expected exception"
    except Exception:
        assert mock_session.rollback.await_count == 1
        assert mock_session.commit.await_count == 0


def test_post_draft_job_skips_402_subscription_block():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"}

    mock_svc = AsyncMock()
    mock_svc.session = AsyncMock()
    mock_svc.create_job = AsyncMock(
        return_value={
            "id": str(uuid.uuid4()),
            "company_id": str(company_id),
            "title": "QA Engineer",
            "slug": "qa-engineer",
            "department": "QA",
            "designation": "QA Engineer",
            "location": "Hyderabad",
            "employment_type": "FULL_TIME",
            "experience_level": "MID",
            "experience_required": "2-4 years",
            "min_experience": 2,
            "max_experience": 4,
            "min_salary": None,
            "max_salary": None,
            "vacancies": 1,
            "job_description": "Test automation",
            "responsibilities": None,
            "requirements": None,
            "benefits": None,
            "status": "DRAFT",
            "created_by": str(user_id),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    )

    app.dependency_overrides[require_recruitment_writer] = lambda: claims
    app.dependency_overrides[get_recruitment_service] = lambda: mock_svc

    try:
        with patch(
            "app.services.entitlement_service.assert_feature_enabled",
            new=AsyncMock(side_effect=AssertionError("Should not block DRAFT job")),
        ):
            client = TestClient(app)
            resp = client.post(
                "/api/v1/jobs",
                json={
                    "title": "QA Engineer",
                    "department": "QA",
                    "location": "Hyderabad",
                    "employment_type": "FULL_TIME",
                    "experience_level": "MID",
                    "description": "Test automation role description",
                    "status": "DRAFT",
                },
            )
        assert resp.status_code == 201, resp.text
        assert resp.json()["data"]["status"] == "DRAFT"
    finally:
        app.dependency_overrides.clear()


def test_offer_endpoint_cors_preflight_and_post():
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"}

    mock_svc = AsyncMock()
    mock_svc.create_offer = AsyncMock(
        return_value={
            "id": str(uuid.uuid4()),
            "application_id": str(app_id),
            "ctc": "1800000.00",
            "joining_date": "2027-01-15",
            "offer_expiry_date": "2027-01-05",
            "status": "SENT",
            "created_by": str(user_id),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "documents": [],
        }
    )

    app.dependency_overrides[require_tenant_admin] = lambda: claims
    app.dependency_overrides[get_recruitment_service] = lambda: mock_svc

    try:
        client = TestClient(app)
        opt_resp = client.options(
            f"/api/v1/applications/{app_id}/offer",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Authorization,Content-Type",
            },
        )
        assert opt_resp.status_code in (200, 204), opt_resp.text
        assert opt_resp.headers.get("access-control-allow-origin") == "http://localhost:3000"

        post_resp = client.post(
            f"/api/v1/applications/{app_id}/offer",
            headers={"Origin": "http://localhost:3000"},
            json={
                "ctc": 1800000,
                "joining_date": "2027-01-15",
                "offer_expiry_date": "2027-01-05",
            },
        )
        assert post_resp.status_code == 201, post_resp.text
        assert post_resp.headers.get("access-control-allow-origin") == "http://localhost:3000"
        assert post_resp.json()["data"]["status"] == "SENT"
    finally:
        app.dependency_overrides.clear()


def test_recruitment_candidates_limit_100_handles_null_ats_score():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"}

    row = {
        "candidate_id": uuid.uuid4(),
        "name": "Jane Smith",
        "email": "jane@example.com",
        "ats_score": None,
        "years_experience": None,
        "status": "APPLIED",
        "created_at": datetime.now(timezone.utc),
    }
    validated = CandidateListItemSchema.model_validate(row)
    assert validated.ats_score == 0.0
    assert validated.years_experience == 0.0

    mock_pipe = MagicMock()
    mock_pipe.repo = AsyncMock()
    mock_pipe.repo.list_candidates = AsyncMock(return_value=([row], 1))

    app.dependency_overrides[require_recruitment_reader] = lambda: claims
    app.dependency_overrides[get_pipeline_service] = lambda: mock_pipe

    try:
        client = TestClient(app)
        resp = client.get("/api/v1/recruitment/candidates?limit=100")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["total"] == 1
        assert data["items"][0]["ats_score"] == 0.0
    finally:
        app.dependency_overrides.clear()


async def test_create_candidate_with_job_id_creates_application_and_returns_application_id():
    company_id = uuid.uuid4()
    job_id = uuid.uuid4()
    app_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    cand = SimpleNamespace(
        id=uuid.uuid4(),
        company_id=company_id,
        first_name="Priya",
        last_name="Nair",
        email="priya@example.com",
        phone="9876543210",
        location="Bengaluru",
        summary=None,
        skills=["QA"],
        tags=None,
        years_experience=Decimal("4.0"),
        current_company="TechCorp",
        current_role="QA Lead",
        expected_salary=Decimal("1800000"),
        notice_days=30,
        resume_path=None,
        resume_name=None,
        source="SOURCING",
        is_talent_pool=False,
        vendor_id=None,
        created_at=now,
        updated_at=now,
    )
    job = SimpleNamespace(id=job_id, company_id=company_id, title="Senior QA", department="QA")
    app_obj = SimpleNamespace(
        id=app_id,
        job_id=job_id,
        status="APPLIED",
        created_at=now,
        updated_at=now,
    )

    mock_session = AsyncMock()
    mock_session.commit = AsyncMock()
    mock_session.rollback = AsyncMock()

    svc = RecruitmentService.__new__(RecruitmentService)
    svc.session = mock_session
    svc.repo = AsyncMock()
    svc.repo.create_candidate = AsyncMock(return_value=cand)
    svc.repo.get_job_by_id = AsyncMock(return_value=job)
    svc.repo.create_application = AsyncMock(return_value=app_obj)

    payload = CandidateCreate(
        first_name="Priya",
        last_name="Nair",
        email="priya@example.com",
        phone="9876543210",
        location="Bengaluru",
        company_id=company_id,
        job_id=job_id,
        source="SOURCING",
    )
    res = await svc.create_candidate(payload)
    assert res.application_id == app_id
    assert len(res.applications) == 1
    assert res.applications[0].id == app_id
    assert res.applications[0].job.title == "Senior QA"
    assert mock_session.commit.await_count == 1


async def test_publish_job_allows_direct_draft_to_published_and_non_prod_publish():
    company_id = uuid.uuid4()
    job_id = uuid.uuid4()
    job = SimpleNamespace(id=job_id, company_id=company_id, status="DRAFT")

    svc = RecruitmentService.__new__(RecruitmentService)
    svc.session = AsyncMock()
    svc.session.commit = AsyncMock()
    svc.repo = AsyncMock()
    svc.repo.get_job_by_id = AsyncMock(return_value=job)
    svc.repo.update_job = AsyncMock()
    svc._ensure_publish_channels_for_job = AsyncMock()
    svc._serialize_job_response = AsyncMock(return_value={"id": str(job_id), "status": "PUBLISHED"})

    res = await svc.update_job_status(job_id, "PUBLISHED", company_id=company_id)
    assert res["status"] == "PUBLISHED"
    svc.repo.update_job.assert_awaited_once_with(job_id, status="PUBLISHED")

    routes = {r.path for r in app.routes}
    assert "/api/v1/jobs/{id}/approve" in routes


async def test_create_job_draft_and_published_handle_missing_department_and_designation():
    from app.schemas.recruitment import JobCreate

    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    for target_status in ("DRAFT", "PUBLISHED"):
        job_id = uuid.uuid4()
        captured = {}

        async def _fake_create_job(**kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                id=job_id,
                company_id=company_id,
                title=kwargs["title"],
                slug=kwargs["slug"],
                department=kwargs["department"],
                designation=kwargs["designation"],
                department_id=kwargs.get("department_id"),
                designation_id=kwargs.get("designation_id"),
                location=kwargs["location"],
                location_id=kwargs.get("location_id"),
                work_mode=kwargs.get("work_mode", "ONSITE"),
                employment_type=kwargs.get("employment_type", "FULL_TIME"),
                experience_required=kwargs.get("experience_required"),
                min_experience=kwargs.get("min_experience", 0),
                max_experience=kwargs.get("max_experience"),
                min_salary=kwargs.get("min_salary"),
                max_salary=kwargs.get("max_salary"),
                currency=kwargs.get("currency", "INR"),
                job_description=kwargs["job_description"],
                requirements=kwargs.get("requirements"),
                responsibilities=kwargs.get("responsibilities"),
                benefits=kwargs.get("benefits"),
                status=kwargs["status"],
                vacancies=kwargs.get("vacancies", 1),
                category=kwargs.get("category"),
                office_location_id=kwargs.get("office_location_id"),
                branch_id=kwargs.get("branch_id"),
                hiring_manager_id=kwargs.get("hiring_manager_id"),
                created_by=kwargs.get("created_by"),
                required_skills=[],
                publish_channels=[],
                applications=[],
                rounds=kwargs.get("rounds"),
                application_form_config=kwargs.get("application_form_config"),
                is_published=kwargs["status"] == "PUBLISHED",
                published_at=now if kwargs["status"] == "PUBLISHED" else None,
                is_deleted=False,
                created_at=now,
                updated_at=now,
            )

        mock_session = AsyncMock()
        mock_dup_result = MagicMock()
        mock_dup_result.scalar_one_or_none.return_value = None
        mock_session.execute = AsyncMock(return_value=mock_dup_result)
        mock_session.add = MagicMock()
        mock_session.flush = AsyncMock()
        mock_session.commit = AsyncMock()
        mock_session.rollback = AsyncMock()

        svc = RecruitmentService.__new__(RecruitmentService)
        svc.session = mock_session
        svc.repo = AsyncMock()
        svc.repo.create_job = AsyncMock(side_effect=_fake_create_job)
        svc.repo.get_job_by_slug = AsyncMock(return_value=None)
        svc.repo.get_job_by_id = AsyncMock(return_value=None)
        svc.repo.add_job_skill = AsyncMock()
        svc._ensure_publish_channels_for_job = AsyncMock()

        payload = JobCreate(
            title="QA Automation Engineer",
            department_id=uuid.uuid4(),
            job_description="Build and maintain automated QA test suites for backend APIs.",
            status=target_status.lower(),
            work_mode="REMOTE",
            skills=[],
        )

        with patch(
            "app.services.recruitment_service.validate_and_resolve_recruitment_refs",
            new=AsyncMock(return_value=payload.model_dump(exclude={"skills"})),
        ):
            res = await svc.create_job(user_id=user_id, payload=payload, company_id=company_id)

        assert captured["department"] == "General"
        assert captured["designation"] == "QA Automation Engineer"
        assert captured["location"] == "Remote"
        assert captured["status"] == target_status
        assert res.status == target_status
        assert mock_session.commit.await_count == 1
        if target_status == "PUBLISHED":
            svc._ensure_publish_channels_for_job.assert_awaited_once()
        else:
            svc._ensure_publish_channels_for_job.assert_not_awaited()


def test_post_jobs_endpoint_draft_and_publish_return_201():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"}
    now = datetime.now(timezone.utc)

    for target_status in ("DRAFT", "PUBLISHED"):
        job_id = uuid.uuid4()
        mock_session = AsyncMock()
        mock_dup_result = MagicMock()
        mock_dup_result.scalar_one_or_none.return_value = None
        mock_session.execute = AsyncMock(return_value=mock_dup_result)
        mock_session.add = MagicMock()
        mock_session.flush = AsyncMock()
        mock_session.commit = AsyncMock()
        mock_session.rollback = AsyncMock()

        svc = RecruitmentService.__new__(RecruitmentService)
        svc.session = mock_session
        svc.repo = AsyncMock()
        svc.repo.get_job_by_slug = AsyncMock(return_value=None)
        svc.repo.get_job_by_id = AsyncMock(return_value=None)
        svc._ensure_publish_channels_for_job = AsyncMock()

        async def _fake_create_job(**kwargs):
            return SimpleNamespace(
                id=job_id,
                company_id=company_id,
                title=kwargs["title"],
                slug=kwargs["slug"],
                department=kwargs["department"],
                designation=kwargs["designation"],
                department_id=None,
                designation_id=None,
                location=kwargs["location"],
                location_id=None,
                work_mode=kwargs.get("work_mode", "ONSITE"),
                employment_type=kwargs.get("employment_type", "FULL_TIME"),
                experience_required=None,
                min_experience=0,
                max_experience=None,
                min_salary=None,
                max_salary=None,
                currency="INR",
                job_description=kwargs["job_description"],
                requirements=None,
                responsibilities=None,
                benefits=None,
                status=kwargs["status"],
                vacancies=1,
                category=None,
                office_location_id=None,
                branch_id=None,
                hiring_manager_id=None,
                created_by=user_id,
                required_skills=[],
                publish_channels=[],
                applications=[],
                rounds=None,
                application_form_config=None,
                is_published=kwargs["status"] == "PUBLISHED",
                published_at=now if kwargs["status"] == "PUBLISHED" else None,
                is_deleted=False,
                created_at=now,
                updated_at=now,
            )

        svc.repo.create_job = AsyncMock(side_effect=_fake_create_job)

        app.dependency_overrides[require_recruitment_writer] = lambda: claims
        app.dependency_overrides[get_recruitment_service] = lambda: svc
        try:
            with patch(
                "app.services.recruitment_service.validate_and_resolve_recruitment_refs",
                new=AsyncMock(
                    return_value={
                        "title": "Backend Engineer",
                        "job_description": "Design and build scalable FastAPI services.",
                        "status": target_status,
                        "work_mode": "ONSITE",
                        "employment_type": "FULL_TIME",
                        "experience_min": 0,
                        "currency": "INR",
                        "openings_count": 1,
                    }
                ),
            ):
                client = TestClient(app)
                resp = client.post(
                    "/api/v1/jobs",
                    json={
                        "title": "Backend Engineer",
                        "department_id": str(uuid.uuid4()),
                        "work_mode": "REMOTE",
                        "job_description": "Design and build scalable FastAPI services.",
                        "status": target_status,
                    },
                )
            assert resp.status_code == 201, resp.text
            body = resp.json()
            data = body["data"]
            assert data["status"] == target_status
            assert data["department"] == "General"
            assert data["designation"] == "Backend Engineer"
        finally:
            app.dependency_overrides.clear()


async def test_serialize_job_response_handles_unloaded_orm_relationships():
    from app.models.recruitment import Job

    now = datetime.now(timezone.utc)
    job = Job(
        id=uuid.uuid4(),
        company_id=uuid.uuid4(),
        title="Platform Engineer",
        slug="platform-engineer",
        department="Engineering",
        designation="Platform Engineer",
        employment_type="FULL_TIME",
        work_mode="REMOTE",
        currency="INR",
        min_experience=2,
        location="Remote",
        vacancies=1,
        job_description="Build resilient backend systems.",
        status="PUBLISHED",
        is_deleted=False,
        created_at=now,
        updated_at=now,
    )

    mock_session = AsyncMock()
    mock_chan_result = MagicMock()
    mock_chan_result.scalar_one_or_none.return_value = None
    mock_session.execute = AsyncMock(return_value=mock_chan_result)

    svc = RecruitmentService.__new__(RecruitmentService)
    svc.session = mock_session

    res = await svc._serialize_job_response(job)
    assert res.title == "Platform Engineer"
    assert res.skills == []
    assert res.status == "PUBLISHED"


def test_post_candidates_with_job_id_and_optional_phone_creates_real_orm_application():
    from app.models.recruitment import Application, Candidate

    company_id = uuid.uuid4()
    job_id = uuid.uuid4()
    claims = {"sub": str(uuid.uuid4()), "company_id": str(company_id), "role": "hr_admin"}
    now = datetime.now(timezone.utc)
    job = SimpleNamespace(id=job_id, company_id=company_id, title="Senior QA", department="QA")

    async def _real_create_candidate(**kwargs):
        obj = Candidate(**kwargs)
        obj.id = uuid.uuid4()
        obj.created_at = now
        obj.updated_at = now
        return obj

    async def _real_create_application(**kwargs):
        # Raises TypeError if any invalid column kwarg (e.g. current_stage) is passed!
        obj = Application(**kwargs)
        obj.id = uuid.uuid4()
        obj.created_at = now
        obj.updated_at = now
        return obj

    mock_session = AsyncMock()
    mock_session.commit = AsyncMock()
    mock_session.rollback = AsyncMock()

    svc = RecruitmentService.__new__(RecruitmentService)
    svc.session = mock_session
    svc.repo = AsyncMock()
    svc.repo.create_candidate = AsyncMock(side_effect=_real_create_candidate)
    svc.repo.get_job_by_id = AsyncMock(return_value=job)
    svc.repo.create_application = AsyncMock(side_effect=_real_create_application)

    app.dependency_overrides[require_tenant_admin] = lambda: claims
    app.dependency_overrides[require_recruitment_writer] = lambda: claims
    app.dependency_overrides[get_recruitment_service] = lambda: svc
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/v1/candidates",
            json={
                "first_name": "Ananya",
                "last_name": "Rao",
                "email": "Ananya.Rao@Example.com",
                "job_id": str(job_id),
                "source": "SOURCING",
            },
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()["data"]
        assert data["email"] == "ananya.rao@example.com"
        assert data["phone"] == ""
        assert data["location"] == "Not specified"
        assert data["application_id"] is not None
        assert len(data["applications"]) == 1
        assert data["applications"][0]["status"] == "APPLIED"
        assert mock_session.commit.await_count == 1
    finally:
        app.dependency_overrides.clear()
