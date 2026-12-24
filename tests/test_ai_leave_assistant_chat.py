"""Tests for AI Leave Assistant fast-path/timeout fallback and AI Hub entitlement gating."""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.api.v1.ai_leave import get_ai_leave_service, require_leave_assistant_access  # noqa: E402
from app.api.v1.chat_assistant import get_chat_service  # noqa: E402
from app.core.rbac import require_employee_or_above  # noqa: E402
from app.main import app  # noqa: E402
from app.services.ai_leave_service import AILeaveService  # noqa: E402
from app.services.leave_assistant_access import LeaveAssistantContext  # noqa: E402


def _make_leave_service():
    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.commit = AsyncMock()

    async def _fake_refresh(obj):
        if getattr(obj, "created_at", None) is None:
            obj.created_at = datetime.now(timezone.utc)

    mock_session.refresh = AsyncMock(side_effect=_fake_refresh)

    svc = AILeaveService.__new__(AILeaveService)
    svc.session = mock_session
    svc.repo = AsyncMock()
    svc.repo.get_company_leave_rules = AsyncMock(
        return_value={
            "policies": [
                {
                    "name": "Annual Leave",
                    "leave_type": "ANNUAL",
                    "days_allowed": 18,
                    "min_advance_notice_days": 3,
                    "sandwich_rule_enabled": False,
                }
            ],
            "settings": {
                "allow_half_day_leave": True,
                "allow_negative_balance": False,
                "require_manager_approval": True,
                "carry_forward_enabled": True,
                "carry_forward_limit": 5,
                "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
            },
        }
    )
    svc.repo.get_company_holidays = AsyncMock(
        return_value=[{"holiday_date": "2026-12-25", "name": "Christmas"}]
    )
    svc.repo.get_employee_balances_read_only = AsyncMock(
        return_value=(
            [{"leave_type": "ANNUAL", "allocated_days": 18, "used_days": 4, "pending_days": 1, "remaining_days": 13}],
            2.0,
        )
    )
    svc.repo.get_upcoming_leaves = AsyncMock(return_value=[])
    return svc


def _make_ctx():
    return LeaveAssistantContext(
        company_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        employee_id=uuid.uuid4(),
        role="employee",
        scope="self",
        allowed_employee_ids=[],
    )


async def test_leave_assistant_chat_fast_path_skips_llm_for_balance_query():
    svc = _make_leave_service()
    ctx = _make_ctx()
    mock_llm = MagicMock()
    mock_llm.chat = AsyncMock(side_effect=AssertionError("LLM should not be called for balance fast-path"))

    with patch("app.services.ai_leave_service.get_llm_client", return_value=mock_llm):
        res = await svc.ask_leave_assistant(ctx, "What is my leave balance?")

    assert res.model == "grounded-fast-path"
    assert "ANNUAL: 13 remaining" in res.answer
    assert "Comp-off balance: 2.0 days" in res.answer
    mock_llm.chat.assert_not_awaited()


async def test_leave_assistant_chat_falls_back_cleanly_on_llm_timeout():
    svc = _make_leave_service()
    ctx = _make_ctx()
    mock_llm = MagicMock()
    mock_llm.chat = AsyncMock(side_effect=asyncio.TimeoutError())

    with patch("app.services.ai_leave_service.get_llm_client", return_value=mock_llm):
        res = await svc.ask_leave_assistant(ctx, "Can I plan a week off next month?")

    assert res.model == "grounded-fallback"
    assert "ANNUAL: 13d left" in res.answer
    mock_llm.chat.assert_awaited_once()


def test_leave_assistant_chat_endpoint_returns_200():
    svc = _make_leave_service()
    ctx = _make_ctx()
    app.dependency_overrides[require_leave_assistant_access] = lambda: ctx
    app.dependency_overrides[get_ai_leave_service] = lambda: svc
    try:
        client = TestClient(app)
        resp = client.post("/api/v1/ai/leave-assistant/chat", json={"query": "Show upcoming holidays"})
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["model"] == "grounded-fast-path"
        assert "Christmas" in data["answer"]
    finally:
        app.dependency_overrides.clear()


def test_ai_hub_chat_conversations_and_stream_skip_402_in_non_prod():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"}

    mock_svc = AsyncMock()
    mock_svc.session = AsyncMock()
    mock_svc.create_conversation = AsyncMock(
        return_value={
            "conversation_id": str(uuid.uuid4()),
            "answer": "Conversation started.",
            "sources": [],
            "charts": [],
            "tables": [],
            "follow_up_prompts": [],
            "confidence": 1.0,
            "tokens_used": 0,
            "latency_ms": 5,
        }
    )

    async def _fake_stream(**kwargs):
        yield "data: {\"chunk\": \"ok\"}\n\n"

    mock_svc.process_chat_stream = _fake_stream

    app.dependency_overrides[require_employee_or_above] = lambda: claims
    app.dependency_overrides[get_chat_service] = lambda: mock_svc
    try:
        with patch(
            "app.services.entitlement_service.assert_feature_enabled",
            new=AsyncMock(side_effect=AssertionError("assert_feature_enabled must not run in non-prod")),
        ), patch(
            "app.services.entitlement_service.increment_ai_usage",
            new=AsyncMock(),
        ):
            client = TestClient(app)
            r1 = client.post("/api/v1/ai-hub/chat-assistant/conversations", json={"title": "Test"})
            assert r1.status_code == 201, r1.text

            r2 = client.post("/api/v1/ai-hub/chat-assistant/stream", json={"query": "Hello"})
            assert r2.status_code == 200, r2.text
    finally:
        app.dependency_overrides.clear()
