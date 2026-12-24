"""Tests for Policy AI chat RAG optimization, timeout guards, and extractive fallback."""

from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.api.v1.policy_ai import get_policy_ai_service, require_policy_assistant_access  # noqa: E402
from app.main import app  # noqa: E402
from app.schemas.policy_ai import PolicyChatRequest  # noqa: E402
from app.services.policy_ai_service import PolicyAIService  # noqa: E402
from app.services.policy_assistant_access import PolicyAssistantContext  # noqa: E402


def _make_policy_service():
    doc_id = uuid.uuid4()
    doc = SimpleNamespace(
        id=doc_id,
        title="Travel & Expense Policy",
        category="TRAVEL",
        raw_content="Employees are eligible for travel reimbursement within 14 days.",
    )
    chunk = SimpleNamespace(
        policy_document_id=doc_id,
        chunk_order=0,
        chunk_text="Domestic flights must be booked in economy class at least 7 days in advance. " * 20,
        document=doc,
    )

    svc = PolicyAIService.__new__(PolicyAIService)
    svc.session = AsyncMock()
    svc.repo = AsyncMock()
    svc.repo.search_published_chunks = AsyncMock(return_value=[(chunk, 0.91)])
    svc.repo.create_policy_interaction = AsyncMock()
    svc._authorized_documents = AsyncMock(return_value=([doc], {doc_id: 1}))
    svc.llm = AsyncMock()
    svc.llm.embed = AsyncMock(return_value=[0.1, 0.2])
    return svc


def _make_ctx():
    return PolicyAssistantContext(
        company_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        employee_id=uuid.uuid4(),
        role="employee",
        department="Engineering",
        scope="self",
    )


async def test_policy_chat_falls_back_cleanly_on_llm_timeout():
    svc = _make_policy_service()
    svc.llm.complete = AsyncMock(side_effect=asyncio.TimeoutError())
    ctx = _make_ctx()

    res = await svc.process_chat_query(PolicyChatRequest(query="What is the flight booking rule?"), ctx=ctx)

    assert res.grounded is True
    assert res.model == "grounded-rag-fallback"
    assert "Travel & Expense Policy" in res.answer
    assert "Domestic flights" in res.answer
    svc.repo.search_published_chunks.assert_awaited_once()
    assert svc.repo.search_published_chunks.await_args.kwargs["top_k"] == 3
    assert svc.llm.complete.await_args.kwargs["num_predict"] == 320


def test_policy_chat_endpoint_returns_200_even_when_llm_unavailable():
    svc = _make_policy_service()
    svc.llm.complete = AsyncMock(side_effect=asyncio.TimeoutError())
    ctx = _make_ctx()

    app.dependency_overrides[require_policy_assistant_access] = lambda: ctx
    app.dependency_overrides[get_policy_ai_service] = lambda: svc
    try:
        client = TestClient(app)
        resp = client.post("/api/v1/ai/policy/chat", json={"query": "What is the flight booking rule?"})
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["grounded"] is True
        assert data["model"] == "grounded-rag-fallback"
        assert len(data["sources"]) == 1
    finally:
        app.dependency_overrides.clear()
