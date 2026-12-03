"""FastAPI router for AI Brain endpoints (/api/v1/ai-brain/*)."""

from __future__ import annotations

import inspect
import uuid
from typing import Annotated, Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import OFFICIAL_SUPER_ADMIN_EMAIL, require_employee_or_above
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.schemas.auth import APIResponse
from app.services.employee_health_service import EmployeeHealthService
from app.services.meeting_ai_service import MeetingAIService
from app.services.ai_workforce_service import AIWorkforceService
from app.services.chat_assistant_service import ChatAssistantService
from app.schemas.chat_assistant import ChatAssistantRequest

router = APIRouter(prefix="/ai-brain", tags=["AI Brain Module"])


def get_company_id_from_claims(claims: dict) -> Optional[uuid.UUID]:
    """Extract and validate company_id from JWT claims enforcing tenant isolation.

    Only an authentic Super Admin without a tenant company_id returns None.
    All tenant users including executives MUST supply a valid company_id UUID.
    """
    if not isinstance(claims, dict):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication claims.",
        )

    role = (claims.get("role") or "").lower().strip()
    email = (claims.get("email") or "").lower().strip()
    raw = claims.get("company_id")

    is_super_admin_claim = (
        role == "super_admin" or (not role and bool(claims.get("is_super_admin")))
    )
    if is_super_admin_claim:
        if email and email != OFFICIAL_SUPER_ADMIN_EMAIL:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Super Admin access required.",
            )
        if not raw:
            return None

    if not raw:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is not associated with a company (missing company_id in token).",
        )
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid company_id in authentication token.",
        ) from exc


def _get_user_uuid_from_claims(claims: dict) -> uuid.UUID:
    raw = claims.get("sub") if isinstance(claims, dict) else None
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing user identity in authentication token.",
        )
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user ID in authentication token.",
        ) from exc


def _accepts_claims_arg(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (ValueError, TypeError):
        return False
    for param in sig.parameters.values():
        if param.name == "claims" or param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return False


@router.post(
    "/meeting-intelligence",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="AI Brain Meeting Intelligence Endpoint",
)
@router.get(
    "/meeting-intelligence",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
)
async def ai_brain_meeting_intelligence(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[dict]:
    """Retrieve meeting intelligence analytics for AI Brain thunk."""
    company_id = get_company_id_from_claims(claims)
    service = MeetingAIService(session=session)
    data = await service.get_dashboard(company_id=company_id)
    return APIResponse[dict](
        success=True,
        message="AI Brain meeting intelligence fetched successfully.",
        data=data.model_dump() if hasattr(data, "model_dump") else data,
        errors=None,
    )


@router.post(
    "/workforce-insights",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="AI Brain Workforce Insights Endpoint",
)
@router.get(
    "/workforce-insights",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
)
async def ai_brain_workforce_insights(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[dict]:
    """Retrieve workforce insights analytics for AI Brain thunk."""
    company_id = get_company_id_from_claims(claims)
    service = AIWorkforceService(session=session)
    data = await service.get_dashboard(company_id=company_id)
    return APIResponse[dict](
        success=True,
        message="AI Brain workforce insights fetched successfully.",
        data=data.model_dump() if hasattr(data, "model_dump") else data,
        errors=None,
    )


@router.post(
    "/employee-health",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="AI Brain Employee Health Endpoint",
)
@router.get(
    "/employee-health",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
)
async def ai_brain_employee_health(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[dict]:
    """Retrieve employee health sentiment analytics for AI Brain thunk."""
    company_id = get_company_id_from_claims(claims)
    service = EmployeeHealthService(session=session)
    data = await service.get_dashboard(company_id=company_id)
    return APIResponse[dict](
        success=True,
        message="AI Brain employee health sentiment fetched successfully.",
        data=data.model_dump() if hasattr(data, "model_dump") else data,
        errors=None,
    )


@router.post(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="AI Brain Chat Completion Endpoint",
)
@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
)
async def ai_brain_chat(
    claims: Annotated[dict, Depends(require_employee_or_above)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    payload: Optional[dict] = None,
) -> APIResponse[dict]:
    """Process autonomous AI Brain agent query."""
    company_id = get_company_id_from_claims(claims)
    user_uuid = _get_user_uuid_from_claims(claims)
    service = ChatAssistantService(session=session)
    query_text = (payload.get("prompt") or payload.get("message") or payload.get("query") if payload else "AI Brain workforce status")
    req = ChatAssistantRequest(query=str(query_text))
    chat_kwargs: dict[str, Any] = {
        "request": req,
        "company_id": company_id,
        "user_id": user_uuid,
    }
    if _accepts_claims_arg(service.process_chat):
        chat_kwargs["claims"] = claims
    data = await service.process_chat(**chat_kwargs)
    return APIResponse[dict](
        success=True,
        message="AI Brain completion generated successfully.",
        data=data.model_dump() if hasattr(data, "model_dump") else data,
        errors=None,
    )
