"""Leave Assistant router for OFC360 / Aurix HRMS Core Modules."""

from __future__ import annotations

import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.schemas.core_modules.ai_assistants import AIQueryRequest, LeaveApplyNLRequest
from app.services.core_modules.ai_assistants_service import AIAssistantsCoreService
from app.services.leave_assistant_access import LeaveAssistantContext, require_leave_assistant_access

router = APIRouter(prefix="/leave-assistant", tags=["Core - AI Leave Assistant"])


def _ok(data: Any, message: str = "Operation successful") -> Dict[str, Any]:
    return {"success": True, "data": data, "message": message}


@router.get("")
@router.get("/")
async def get_leave_assistant_status(
    ctx: LeaveAssistantContext = Depends(require_leave_assistant_access),
):
    return _ok({
        "status": "ONLINE",
        "agent": "OFC360 Leave Assistant",
        "supported_features": [
            "Natural Language Policy Queries",
            "Leave Eligibility Verification",
            "One-shot Leave Application",
            "Leave Balance Explanations",
        ],
    })


@router.post("/query")
async def query_leave_assistant(
    payload: AIQueryRequest,
    ctx: LeaveAssistantContext = Depends(require_leave_assistant_access),
    session: AsyncSession = Depends(get_db_session),
):
    srv = AIAssistantsCoreService(session)
    res = await srv.query_leave(payload.text or "", user_id=ctx.user_id, company_id=ctx.company_id)
    return _ok(res)


@router.post("/apply")
async def apply_leave_natural_language(
    payload: LeaveApplyNLRequest,
    ctx: LeaveAssistantContext = Depends(require_leave_assistant_access),
    session: AsyncSession = Depends(get_db_session),
):
    srv = AIAssistantsCoreService(session)
    res = await srv.apply_leave_nl(
        payload.natural_language_prompt,
        user_id=ctx.user_id,
        company_id=ctx.company_id,
        leave_type=payload.leave_type,
        start_date_str=payload.start_date,
        end_date_str=payload.end_date,
        role=ctx.role,
    )
    return _ok(res)


@router.get("/history")
async def get_leave_query_history(
    ctx: LeaveAssistantContext = Depends(require_leave_assistant_access),
    session: AsyncSession = Depends(get_db_session),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    srv = AIAssistantsCoreService(session)
    res = await srv.get_leave_history(user_id=ctx.user_id, company_id=ctx.company_id, page=page, limit=limit)
    return _ok(res)
