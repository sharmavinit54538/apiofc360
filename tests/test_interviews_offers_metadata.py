"""Tests for candidate & job metadata enrichment in GET /api/v1/interviews and GET /api/v1/offers."""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.core.rbac import require_tenant_admin  # noqa: E402
from app.main import app  # noqa: E402
from app.services.recruitment_service import RecruitmentService, get_recruitment_service  # noqa: E402


def test_list_interviews_and_offers_include_candidate_and_job_metadata():
    now = datetime.now(timezone.utc)
    company_id = uuid.uuid4()
    cand_id = uuid.uuid4()
    job_id = uuid.uuid4()
    app_id = uuid.uuid4()
    claims = {"sub": str(uuid.uuid4()), "company_id": str(company_id), "role": "hr_admin"}

    job = SimpleNamespace(id=job_id, title="Senior QA Engineer")
    app_obj = SimpleNamespace(
        id=app_id,
        candidate_id=cand_id,
        first_name="Priya",
        last_name="Nair",
        job_id=job_id,
        job=job,
    )
    round_obj = SimpleNamespace(
        id=uuid.uuid4(),
        round_name="Technical Round 1",
        round_order=0,
        feedback=None,
        score=None,
        status="SCHEDULED",
        interviewer_name="Vinit Sharma",
        conducted_at=None,
        schedules=[],
    )
    sched_obj = SimpleNamespace(
        id=uuid.uuid4(),
        interview_date=date(2026, 12, 28),
        interview_time=time(14, 30),
        mode="ONLINE",
        meeting_url="https://meet.example.com/123",
        office_address=None,
    )
    interview = SimpleNamespace(
        id=uuid.uuid4(),
        application_id=app_id,
        status="SCHEDULED",
        current_round_index=0,
        created_at=now,
        updated_at=now,
        booking_url=None,
        email_sent=True,
        application=app_obj,
        rounds=[round_obj],
        schedules=[sched_obj],
    )
    offer = SimpleNamespace(
        id=uuid.uuid4(),
        application_id=app_id,
        ctc=Decimal("1800000.00"),
        joining_date=date(2027, 2, 1),
        offer_expiry_date=date(2027, 1, 15),
        status="RELEASED",
        created_by=uuid.uuid4(),
        created_at=now,
        documents=[],
        application=app_obj,
    )

    svc = RecruitmentService.__new__(RecruitmentService)
    svc.session = AsyncMock()
    svc.repo = AsyncMock()
    svc.repo.list_interviews = AsyncMock(return_value=[interview])
    svc.repo.list_offers = AsyncMock(return_value=[offer])
    svc.repo.count_offers = AsyncMock(return_value=1)

    app.dependency_overrides[require_tenant_admin] = lambda: claims
    app.dependency_overrides[get_recruitment_service] = lambda: svc
    try:
        client = TestClient(app)

        r_int = client.get("/api/v1/interviews")
        assert r_int.status_code == 200, r_int.text
        int_item = r_int.json()["data"][0]
        assert int_item["candidate_id"] == str(cand_id)
        assert int_item["candidate_name"] == "Priya Nair"
        assert int_item["job_id"] == str(job_id)
        assert int_item["job_title"] == "Senior QA Engineer"
        assert int_item["interviewer_name"] == "Vinit Sharma"
        assert int_item["scheduled_date"] == "2026-12-28"
        assert int_item["scheduled_time"] == "14:30:00"
        assert int_item["scheduled_at"] == "2026-12-28T14:30:00"

        r_off = client.get("/api/v1/offers")
        assert r_off.status_code == 200, r_off.text
        off_item = r_off.json()["data"]["items"][0]
        assert off_item["candidate_id"] == str(cand_id)
        assert off_item["candidate_name"] == "Priya Nair"
        assert off_item["job_id"] == str(job_id)
        assert off_item["job_title"] == "Senior QA Engineer"
    finally:
        app.dependency_overrides.clear()
