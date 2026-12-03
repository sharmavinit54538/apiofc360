"""Autopilot HR Agent chat integration backed by grounded HRIntelligenceEngine with safe fallback."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Optional

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.llm.client import get_llm_client

logger = logging.getLogger(__name__)


class Advice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    response: str = Field(min_length=1, max_length=12000)


async def _load_history_and_persist_turn(
    db: AsyncSession,
    *,
    conv_uuid: uuid.UUID,
    company_id: Optional[uuid.UUID],
    user_id: Optional[uuid.UUID],
    message: str,
) -> tuple[list[Any], bool]:
    """Safely load prior conversation messages for follow-up context (non-fatal if unavailable)."""
    try:
        from app.models.ai import AIConversation, AIMessage

        stmt = select(AIConversation).where(AIConversation.id == conv_uuid)
        if company_id is not None:
            stmt = stmt.where(AIConversation.company_id == company_id)
        if user_id is not None:
            stmt = stmt.where(AIConversation.user_id == user_id)
        conv = (await db.execute(stmt)).scalar_one_or_none()
        if conv is None or conv.company_id != company_id:
            return [], False

        msg_stmt = (
            select(AIMessage)
            .where(AIMessage.conversation_id == conv_uuid)
            .order_by(desc(AIMessage.created_at))
            .limit(10)
        )
        msgs = list(reversed((await db.execute(msg_stmt)).scalars().all()))
        return msgs, True
    except Exception as exc:
        logger.debug("Autopilot chat history load skipped: %s", exc)
        return [], False


async def _persist_agent_messages(
    db: AsyncSession,
    *,
    conv_uuid: uuid.UUID,
    conv_exists: bool,
    company_id: Optional[uuid.UUID],
    user_id: Optional[uuid.UUID],
    user_message: str,
    assistant_message: str,
    assistant_meta: dict[str, Any],
) -> None:
    """Persist Autopilot agent chat turn safely without failing the response if tables are absent."""
    if company_id is None or user_id is None:
        return
    try:
        from app.models.ai import AIConversation, AIMessage

        in_tx = bool(db.in_transaction()) if callable(getattr(db, "in_transaction", None)) else False

        async def _write() -> None:
            if not conv_exists:
                conv = AIConversation(
                    id=conv_uuid,
                    user_id=user_id,
                    company_id=company_id,
                    title=(user_message or "Autopilot HR Agent")[:80],
                )
                db.add(conv)
                await db.flush()
            db.add(
                AIMessage(
                    conversation_id=conv_uuid,
                    role="user",
                    message=user_message,
                    message_metadata={"channel": "autopilot_agent"},
                )
            )
            db.add(
                AIMessage(
                    conversation_id=conv_uuid,
                    role="assistant",
                    message=assistant_message,
                    message_metadata=assistant_meta,
                )
            )
            await db.flush()

        if in_tx:
            async with db.begin_nested():
                await _write()
        else:
            await _write()
            await db.commit()
    except Exception as exc:
        logger.debug("Autopilot agent history persistence skipped: %s", exc)


async def chat(
    message: str,
    context: dict[str, Any] | None = None,
    conversation_id: uuid.UUID | str | None = None,
    *,
    db: AsyncSession | None = None,
    claims: dict[str, Any] | None = None,
    company_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Process Autopilot HR Agent conversation through grounded HRIntelligenceEngine when authorized."""
    conv_uuid: uuid.UUID
    if isinstance(conversation_id, uuid.UUID):
        conv_uuid = conversation_id
    elif isinstance(conversation_id, str) and conversation_id.strip():
        try:
            conv_uuid = uuid.UUID(conversation_id.strip())
        except ValueError:
            conv_uuid = uuid.uuid4()
    else:
        conv_uuid = uuid.uuid4()

    # User-supplied `context` is untrusted text only — never used for authorization or tenant scoping.
    if db is not None and claims is not None and getattr(settings, "is_ai_hr_tools_enabled", False):
        from app.services.ai_assistant.engine import get_hr_intelligence_engine

        history_msgs, conv_exists = await _load_history_and_persist_turn(
            db,
            conv_uuid=conv_uuid,
            company_id=company_id,
            user_id=user_id,
            message=message,
        )
        engine = get_hr_intelligence_engine()
        result = await engine.run(
            db,
            query=message,
            claims=claims,
            company_id=company_id,
            history_messages=history_msgs,
            allow_llm_refiner=True,
            allow_llm_synthesis=False,
        )
        assistant_meta = {
            "channel": "autopilot_agent",
            "tool_context": result.tool_context,
            "tool_used": result.tool_used,
            "response_type": result.response_type,
            "data_status": result.data_status,
            "as_of": result.as_of,
            "source": result.source,
            "pagination": result.pagination.model_dump() if result.pagination else None,
            "warnings": list(result.warnings),
        }
        await _persist_agent_messages(
            db,
            conv_uuid=conv_uuid,
            conv_exists=conv_exists,
            company_id=company_id,
            user_id=user_id,
            user_message=message,
            assistant_message=result.answer,
            assistant_meta=assistant_meta,
        )
        return {
            "conversation_id": str(conv_uuid),
            "response": result.answer,
            "proposed_actions": [],
            "requires_approval": False,
            "tables": [t.model_dump() for t in result.tables],
            "charts": [c.model_dump() for c in result.charts],
            "sources": [s.model_dump() for s in result.sources],
            "suggestions": list(result.suggestions),
            "response_type": result.response_type,
            "data_status": result.data_status,
            "as_of": result.as_of,
            "source": result.source,
            "tool_used": result.tool_used,
            "pagination": result.pagination.model_dump() if result.pagination else None,
            "warnings": list(result.warnings),
        }

    # Legacy fallback when feature flag is off or DB/claims are absent: read-only LLM advice
    messages = [
        {
            "role": "system",
            "content": (
                "You are OFC360's HR assistant. Provide advice only. You have no employee database or "
                "execution tools. Never claim that an action was performed, or invent employee facts, "
                "payroll amounts, or confidence scores. Explain that HR/financial changes require an "
                "authorized user's explicit approval in the relevant workflow. Return JSON with exactly "
                "one string field: response."
            ),
        },
        {"role": "user", "content": message},
    ]
    try:
        raw = await asyncio.wait_for(get_llm_client().chat(messages, json_mode=True, temperature=0.1), timeout=30)
        advice = Advice.model_validate_json(raw)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise HTTPException(503, "AI provider is unavailable or returned an invalid response.") from exc
    return {
        "conversation_id": str(conv_uuid),
        "response": advice.response,
        "proposed_actions": [],
        "requires_approval": False,
        "tables": [],
        "charts": [],
        "sources": [],
        "suggestions": [],
        "response_type": "answer",
        "data_status": None,
        "as_of": None,
        "source": "ofc360:autopilot_advice",
        "tool_used": None,
        "pagination": None,
        "warnings": [],
    }
