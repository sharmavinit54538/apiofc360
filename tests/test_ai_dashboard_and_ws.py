"""Tests for GET /api/v1/ai/dashboard endpoint and /api/v1/connect/ws WebSocket verification."""

from __future__ import annotations

import uuid
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.api.connect import router as connect_router
from app.api.v1.ai import router as ai_router
from app.core.exceptions import install_exception_handlers
from app.core.rate_limiter import RateLimitMiddleware
from app.db.database import AsyncSessionLocal
from app.middleware.request_id import RequestIDMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.middleware.tenant_context import TenantContextMiddleware
from app.middleware.timing import TimingMiddleware
from app.models.ai_hub import AgentRun
from app.models.ai_recruitment.resume import AIResumeDocument
from app.models.company import Company
from app.models.core_modules import AIInteraction
from app.models.user import User, UserRole
from app.utils.jwt import create_access_token


def _build_test_app() -> FastAPI:
    try:
        from app.main import app as full_app
        return full_app
    except ModuleNotFoundError:
        test_app = FastAPI()
        test_app.add_middleware(RateLimitMiddleware)
        test_app.add_middleware(TimingMiddleware)
        test_app.add_middleware(SecurityHeadersMiddleware)
        test_app.add_middleware(TenantContextMiddleware)
        test_app.add_middleware(RequestIDMiddleware)
        install_exception_handlers(test_app)
        test_app.include_router(ai_router, prefix="/api/v1")
        test_app.include_router(connect_router, prefix="/api/v1")
        return test_app


app = _build_test_app()


async def _cleanup_dashboard_test_rows(
    company_ids: list[uuid.UUID],
    user_ids: list[uuid.UUID],
) -> None:
    async with AsyncSessionLocal() as session:
        if company_ids:
            await session.execute(
                text("DELETE FROM ai_interactions WHERE company_id = ANY(:cids)"),
                {"cids": company_ids},
            )
            await session.execute(
                text("DELETE FROM ai_resume_documents WHERE company_id = ANY(:cids)"),
                {"cids": company_ids},
            )
            await session.execute(
                text("DELETE FROM agent_runs WHERE company_id = ANY(:cids)"),
                {"cids": company_ids},
            )
        if user_ids:
            await session.execute(
                text("DELETE FROM users WHERE id = ANY(:uids)"),
                {"uids": user_ids},
            )
        if company_ids:
            await session.execute(
                text("DELETE FROM companies WHERE id = ANY(:cids)"),
                {"cids": company_ids},
            )
        await session.commit()


@pytest_asyncio.fixture
async def ai_dashboard_seed():
    """Seed two isolated tenants with real AI activity in Company A and none in Company B."""
    company_a = uuid.uuid4()
    company_b = uuid.uuid4()
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    company_ids = [company_a, company_b]
    user_ids = [user_a, user_b]

    await _cleanup_dashboard_test_rows(company_ids, user_ids)

    async with AsyncSessionLocal() as session:
        session.add_all([
            Company(id=company_a, name=f"AI Dash Alpha {company_a.hex[:6]}", hr_settings={}),
            Company(id=company_b, name=f"AI Dash Beta {company_b.hex[:6]}", hr_settings={}),
        ])
        await session.flush()
        session.add_all([
            User(
                id=user_a,
                company_id=company_a,
                name="Alpha HR Admin",
                email=f"alpha-{user_a.hex[:6]}@test.local",
                phone=f"9{user_a.int % 1000000000:09d}",
                password_hash="hash",
                role=UserRole.HR_ADMIN,
                is_active=True,
                is_verified=True,
                account_status="ACTIVE",
            ),
            User(
                id=user_b,
                company_id=company_b,
                name="Beta HR Admin",
                email=f"beta-{user_b.hex[:6]}@test.local",
                phone=f"9{user_b.int % 1000000000:09d}",
                password_hash="hash",
                role=UserRole.HR_ADMIN,
                is_active=True,
                is_verified=True,
                account_status="ACTIVE",
            ),
        ])
        await session.flush()
        session.add_all([
            AIResumeDocument(
                id=uuid.uuid4(),
                company_id=company_a,
                file_path="resumes/sample_a.pdf",
                file_name="sample_a.pdf",
                file_size=1024,
                file_type="pdf",
                parse_status="COMPLETED",
                candidate_name="Priya Nair",
            ),
            AIInteraction(
                id=uuid.uuid4(),
                company_id=company_a,
                user_id=user_a,
                module="policy_assistant",
                prompt="What is the maternity leave duration?",
                response="26 weeks as per statutory policy.",
            ),
            AgentRun(
                id=uuid.uuid4(),
                company_id=company_a,
                agent_id="policy_compliance",
                user_id=user_a,
                status="COMPLETED",
            ),
        ])
        await session.commit()

    yield {
        "company_a": company_a,
        "company_b": company_b,
        "user_a": user_a,
        "token_a": create_access_token(user_id=str(user_a), role="hr_admin", company_id=str(company_a)),
        "token_b": create_access_token(user_id=str(user_b), role="hr_admin", company_id=str(company_b)),
    }

    await _cleanup_dashboard_test_rows(company_ids, user_ids)


@pytest.mark.asyncio
async def test_ai_dashboard_requires_authentication():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.get("/api/v1/ai/dashboard")
        assert res.status_code == 401


@pytest.mark.asyncio
async def test_ai_dashboard_returns_tenant_scoped_metrics_and_blocks_cross_tenant(ai_dashboard_seed):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        res_a = await ac.get(
            "/api/v1/ai/dashboard",
            headers={"Authorization": f"Bearer {ai_dashboard_seed['token_a']}"},
        )
        assert res_a.status_code == 200
        body_a = res_a.json()
        assert body_a["success"] is True
        data_a = body_a["data"]
        assert data_a["resumes_screened"] == 1
        assert data_a["policy_queries"] == 1
        assert data_a["completed_agent_runs"] == 1
        assert data_a["hours_saved"] > 0
        assert data_a["has_data"] is True
        assert len(data_a["recent_activity"]) == 3

        res_b = await ac.get(
            "/api/v1/ai/dashboard",
            headers={"Authorization": f"Bearer {ai_dashboard_seed['token_b']}"},
        )
        assert res_b.status_code == 200, res_b.text
        data_b = res_b.json()["data"]
        assert data_b["resumes_screened"] == 0
        assert data_b["policy_queries"] == 0
        assert data_b["has_data"] is False
        assert data_b["recent_activity"] == []

        cross_res = await ac.get(
            f"/api/v1/ai/dashboard?company_id={ai_dashboard_seed['company_a']}",
            headers={"Authorization": f"Bearer {ai_dashboard_seed['token_b']}"},
        )
        assert cross_res.status_code == 403


def test_connect_websocket_endpoint_accepts_authenticated_ping():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    token = create_access_token(user_id=user_id, role="hr_admin", company_id=company_id)
    with TestClient(app) as client:
        with client.websocket_connect(f"/api/v1/connect/ws?token={token}") as ws:
            ws.send_json({"event": "ping", "timestamp": 1700000000})
            msg = ws.receive_json()
            assert msg.get("type") == "pong" or msg.get("event") == "pong"


def test_connect_websocket_endpoint_rejects_missing_or_invalid_token():
    with TestClient(app) as client:
        with pytest.raises(Exception):
            with client.websocket_connect("/api/v1/connect/ws"):
                pass
        with pytest.raises(Exception):
            with client.websocket_connect("/api/v1/connect/ws?token=invalid.jwt.token"):
                pass
