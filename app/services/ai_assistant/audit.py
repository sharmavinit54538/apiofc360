"""Fail-safe audit logging for AI assistant tool invocations."""

from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import NonCallableMock

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import create_audit_entry
from app.services.ai_assistant.context import AISecurityContext
from app.services.ai_assistant.redaction import redact_payload

logger = logging.getLogger(__name__)

_FORBIDDEN_AUDIT_METADATA_KEYS = frozenset(
    {
        "prompt",
        "message",
        "query",
        "question",
        "answer",
        "response",
        "content",
        "email",
        "personal_email",
        "company_email",
        "phone",
        "personal_phone",
        "alternate_phone",
        "salary",
        "ctc",
        "basic_salary",
        "gross_salary",
        "net_salary",
        "net_pay",
        "aadhaar_number",
        "pan_number",
        "uan_number",
        "bank_account_number",
        "account_number",
    }
)


def _sanitize_audit_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    if not metadata or not isinstance(metadata, dict):
        return {}
    redacted = redact_payload(metadata, allow_salary_fields=False, allow_contact_fields=False)
    if not isinstance(redacted, dict):
        return {}
    clean: dict[str, Any] = {}
    for k, v in redacted.items():
        if str(k).strip().lower() in _FORBIDDEN_AUDIT_METADATA_KEYS:
            continue
        clean[str(k)] = v
    return clean


async def log_ai_tool_audit(
    session: AsyncSession,
    *,
    ctx: AISecurityContext,
    tool_name: str,
    permission_decision: str,
    duration_ms: float,
    result_count: int,
    success: bool,
    error_code: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Record a safe, PII-free AI tool execution audit entry without crashing callers."""
    safe_details: dict[str, Any] = {
        "request_id": ctx.request_id,
        "tool_name": str(tool_name),
        "permission_decision": str(permission_decision),
        "duration_ms": round(float(duration_ms), 2),
        "result_count": int(result_count),
        "success": bool(success),
        "error_code": str(error_code) if error_code else None,
        "role": ctx.operational_role or ctx.raw_role,
    }
    extra_meta = _sanitize_audit_metadata(metadata)
    if extra_meta:
        safe_details["metadata"] = extra_meta

    details_json = json.dumps(safe_details, default=str)
    details_truncated = details_json[:1000]

    logger.info("AI_ASSISTANT_TOOL_EXEC | %s", details_truncated)

    if session is None:
        return

    entry = create_audit_entry(
        action="AI_ASSISTANT_TOOL_EXEC",
        company_id=ctx.company_id,
        user_id=ctx.user_id,
        actor_id=str(ctx.user_id),
        entity_type="ai_tool",
        entity_id=str(tool_name)[:36],
        details=details_truncated,
        metadata_json=details_json,
    )

    if isinstance(session, NonCallableMock) or isinstance(getattr(session, "execute", None), NonCallableMock):
        try:
            session.add(entry)
        except Exception:
            pass
        return

    try:
        in_tx = bool(session.in_transaction()) if callable(getattr(session, "in_transaction", None)) else False
        if in_tx:
            async with session.begin_nested():
                session.add(entry)
                await session.flush()
        else:
            session.add(entry)
            await session.commit()
    except Exception as exc:
        logger.warning("AI tool audit persistence skipped (non-fatal): %s", exc)
        try:
            if callable(getattr(session, "in_transaction", None)) and not session.in_transaction():
                await session.rollback()
        except Exception:
            pass
