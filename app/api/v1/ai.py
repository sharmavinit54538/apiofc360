"""AI Chat Assistant API endpoints."""

import logging
import uuid
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, Query, status, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.ai import AIConversation, AIMessage
from app.models.ai_hub import AgentRun
from app.models.ai_recruitment.resume import AIResumeDocument
from app.models.core_modules import AIInteraction
from app.models.employee_risk import EmployeeRiskAssessment
from app.schemas.auth import APIResponse
from app.schemas.ai import (
    ChatRequest,
    ChatResponse,
    ConversationDetail,
    ConversationSummary,
    RenameRequest,
)
from app.services.ai_service import AIService, get_ai_service
from app.services.ollama_client import ollama_client
from app.core.config import settings
from app.core.rbac import OFFICIAL_SUPER_ADMIN_EMAIL

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ai", tags=["AI Chat Assistant"])


@router.get(
    "/health",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="AI Assistant health check (admin/super-admin only)",
)
async def ai_health(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> APIResponse[dict]:
    """Health check for AI Assistant: Ollama connectivity, model availability, DB status.
    Restricted to admin/super-admin roles.
    """
    role = claims.get("role", "").lower()
    is_admin = role in {"admin", "hr_admin", "super_admin", "SUPER_ADMIN"} or claims.get("is_super_admin")
    if not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required for AI health check.",
        )

    from app.llm.client import get_llm_client
    from sqlalchemy import text
    from app.db.database import engine

    request_id = uuid.uuid4().hex[:8]
    base_url = settings.OLLAMA_BASE_URL
    host_only = base_url.replace("http://", "").replace("https://", "").split(":")[0] if base_url else "unknown"
    
    # Check Ollama
    ollama_reachable = False
    installed_models = []
    configured_models = {
        "sql": getattr(settings, "AI_SQL_MODEL", settings.OLLAMA_MODEL),
        "answer": getattr(settings, "AI_ANSWER_MODEL", settings.OLLAMA_MODEL),
    }
    models_missing = []
    last_error = None
    
    try:
        llm_client = get_llm_client()
        health = await llm_client.check_health()
        ollama_reachable = health.get("healthy", False)
        installed_models = health.get("models", [])
        
        # Check configured models
        for model in configured_models.values():
            if model and model not in installed_models:
                model_base = model.split(":")[0]
                if not any(m.split(":")[0] == model_base for m in installed_models):
                    models_missing.append(model)
    except Exception as e:
        last_error = str(e)
        logger.error("AI health check Ollama error (req_id=%s): %s", request_id, e)

    # Check DB
    db_ok = False
    schema_tables_loaded = False
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        db_ok = True
        # Check if schema cache has tables loaded
        from app.services.ai_service import schema_cache
        schema_tables_loaded = bool(schema_cache.tables)
    except Exception as e:
        last_error = last_error or str(e)
        logger.error("AI health check DB error (req_id=%s): %s", request_id, e)

    return APIResponse[dict](
        success=True,
        message="AI health check completed.",
        data={
            "ollama_reachable": ollama_reachable,
            "base_url": host_only,
            "installed_models": installed_models,
            "configured_models": configured_models,
            "models_missing": models_missing,
            "db_ok": db_ok,
            "schema_tables_loaded": schema_tables_loaded,
            "last_error": last_error,
        },
        errors=None,
    )


@router.post(
    "/chat",
    summary="Send a message to the AI Chat Assistant (Streaming)",
)
async def chat_message(
    payload: ChatRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[AIService, Depends(get_ai_service)],
) -> StreamingResponse:
    """Send a query to OFC HR AI, streaming database-grounded response details chunk by chunk."""
    raw_sub = claims.get("sub") if isinstance(claims, dict) else None
    try:
        user_id = uuid.UUID(str(raw_sub))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user identity in authentication token.",
        ) from exc

    role = str(claims.get("role") or "").strip().lower()
    email = str(claims.get("email") or "").strip().lower()
    is_super_admin = role == "super_admin" or (not role and bool(claims.get("is_super_admin")))
    if is_super_admin and email and email != OFFICIAL_SUPER_ADMIN_EMAIL:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admin access required.",
        )

    co_id_str = claims.get("company_id")
    company_id: Optional[uuid.UUID] = None
    if co_id_str:
        try:
            company_id = uuid.UUID(str(co_id_str))
        except (ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid company_id in authentication token.",
            ) from exc
    elif not is_super_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is not associated with a company.",
        )

    # Error Handling: Check if Ollama is running, else return 503
    is_healthy = await ollama_client.check_health()
    if not is_healthy:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ollama AI model server is offline/unavailable.",
        )

    generator = service.send_message_stream(
        user_id=user_id,
        company_id=company_id,
        message=payload.message,
        conversation_id=payload.conversation_id,
        claims=claims,
    )
    return StreamingResponse(generator, media_type="text/event-stream")


@router.get(
    "/history",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[ConversationSummary]],
    summary="Get user conversation list",
)
async def get_history(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[AIService, Depends(get_ai_service)],
) -> APIResponse[list[ConversationSummary]]:
    """Retrieve all past chat conversations for the authorized user."""
    user_id = uuid.UUID(claims.get("sub"))
    history = await service.get_history(user_id)
    return APIResponse[list[ConversationSummary]](
        success=True,
        message="Conversation history retrieved successfully.",
        data=history,
        errors=None,
    )


@router.get(
    "/history/{conversation_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ConversationDetail],
    summary="Get conversation detail",
)
async def get_conversation(
    conversation_id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[AIService, Depends(get_ai_service)],
) -> APIResponse[ConversationDetail]:
    """Retrieve full message logs for a single chat conversation."""
    user_id = uuid.UUID(claims.get("sub"))
    detail = await service.get_conversation(user_id, conversation_id)
    return APIResponse[ConversationDetail](
        success=True,
        message="Conversation detail retrieved successfully.",
        data=detail,
        errors=None,
    )


@router.patch(
    "/history/{conversation_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ConversationSummary],
    summary="Rename conversation title",
)
async def rename_conversation(
    conversation_id: uuid.UUID,
    payload: RenameRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[AIService, Depends(get_ai_service)],
) -> APIResponse[ConversationSummary]:
    """Change the title of an existing conversation."""
    user_id = uuid.UUID(claims.get("sub"))
    updated = await service.rename_conversation(user_id, conversation_id, payload.title)
    return APIResponse[ConversationSummary](
        success=True,
        message="Conversation title updated successfully.",
        data=updated,
        errors=None,
    )


@router.delete(
    "/history/{conversation_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Delete conversation session",
)
async def delete_conversation(
    conversation_id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[AIService, Depends(get_ai_service)],
) -> APIResponse[None]:
    """Delete a single chat conversation and its messages."""
    user_id = uuid.UUID(claims.get("sub"))
    await service.delete_conversation(user_id, conversation_id)
    return APIResponse[None](
        success=True,
        message="Conversation deleted successfully.",
        data=None,
        errors=None,
    )


@router.post(
    "/clear",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Clear all conversations",
)
async def clear_history(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[AIService, Depends(get_ai_service)],
) -> APIResponse[None]:
    """Clear all chat history logs for the current user."""
    user_id = uuid.UUID(claims.get("sub"))
    await service.clear_history(user_id)
    return APIResponse[None](
        success=True,
        message="All chat history cleared successfully.",
        data=None,
        errors=None,
    )


@router.get(
    "/suggestions",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[str]],
    summary="Get dynamic AI prompt suggestions",
)
async def get_suggestions(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[AIService, Depends(get_ai_service)],
) -> APIResponse[list[str]]:
    """Retrieve suggested queries based on real-time workforce context."""
    suggestions = await service.get_suggestions()
    return APIResponse[list[str]](
        success=True,
        message="Dynamic query suggestions retrieved.",
        data=suggestions,
        errors=None,
    )


def _resolve_ai_dashboard_company_scope(
    claims: dict,
    requested_company_id: Optional[uuid.UUID],
) -> Optional[uuid.UUID]:
    """Validate and scope company_id from JWT claims with strict tenant isolation."""
    role = str(claims.get("role") or "").strip().lower()
    email = str(claims.get("email") or "").strip().lower()
    is_platform_admin = role == "super_admin" or (not role and bool(claims.get("is_super_admin")))
    if is_platform_admin and email and email != OFFICIAL_SUPER_ADMIN_EMAIL:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admin access required.",
        )

    token_cid: Optional[uuid.UUID] = None
    raw_cid = claims.get("company_id")
    if raw_cid:
        try:
            token_cid = uuid.UUID(str(raw_cid))
        except (ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid company_id format in authentication token.",
            ) from exc

    if requested_company_id is not None:
        if not is_platform_admin and requested_company_id != token_cid:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Cross-company AI dashboard access is forbidden.",
            )
        return requested_company_id

    if not is_platform_admin and token_cid is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is not associated with a company.",
        )

    return token_cid


@router.get(
    "/dashboard",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict[str, Any]],
    summary="Get unified AI Command Center dashboard summary",
)
async def get_ai_dashboard_summary(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    company_id: Optional[uuid.UUID] = Query(None, description="Optional company filter for super admins"),
) -> APIResponse[dict[str, Any]]:
    """Return real, tenant-scoped AI Command Center summary metrics and recent AI activity."""
    scoped_cid = _resolve_ai_dashboard_company_scope(claims, company_id)

    resume_stmt = select(func.count(AIResumeDocument.id)).where(
        AIResumeDocument.parse_status == "COMPLETED"
    )
    policy_stmt = select(func.count(AIInteraction.id)).where(
        AIInteraction.module == "policy_assistant"
    )
    chat_stmt = (
        select(func.count(AIMessage.id))
        .join(AIConversation, AIMessage.conversation_id == AIConversation.id)
        .where(AIMessage.role == "user")
    )
    risk_stmt = select(func.count(EmployeeRiskAssessment.id)).where(
        EmployeeRiskAssessment.overall_risk_level.in_(["HIGH", "CRITICAL"])
    )
    agent_runs_stmt = select(func.count(AgentRun.id)).where(AgentRun.status == "COMPLETED")

    recent_resumes_stmt = (
        select(AIResumeDocument.candidate_name, AIResumeDocument.file_name, AIResumeDocument.created_at)
        .where(AIResumeDocument.parse_status == "COMPLETED")
        .order_by(AIResumeDocument.created_at.desc())
        .limit(5)
    )
    recent_interactions_stmt = (
        select(AIInteraction.module, AIInteraction.prompt, AIInteraction.created_at)
        .order_by(AIInteraction.created_at.desc())
        .limit(5)
    )
    recent_agent_runs_stmt = (
        select(AgentRun.agent_id, AgentRun.status, AgentRun.started_at)
        .order_by(AgentRun.started_at.desc())
        .limit(5)
    )

    if scoped_cid is not None:
        resume_stmt = resume_stmt.where(AIResumeDocument.company_id == scoped_cid)
        policy_stmt = policy_stmt.where(AIInteraction.company_id == scoped_cid)
        chat_stmt = chat_stmt.where(AIConversation.company_id == scoped_cid)
        risk_stmt = risk_stmt.where(EmployeeRiskAssessment.company_id == scoped_cid)
        agent_runs_stmt = agent_runs_stmt.where(AgentRun.company_id == scoped_cid)
        recent_resumes_stmt = recent_resumes_stmt.where(AIResumeDocument.company_id == scoped_cid)
        recent_interactions_stmt = recent_interactions_stmt.where(AIInteraction.company_id == scoped_cid)
        recent_agent_runs_stmt = recent_agent_runs_stmt.where(AgentRun.company_id == scoped_cid)

    resumes_screened = int((await db.execute(resume_stmt)).scalar() or 0)
    policy_queries = int((await db.execute(policy_stmt)).scalar() or 0)
    chat_queries = int((await db.execute(chat_stmt)).scalar() or 0)
    risk_alerts = int((await db.execute(risk_stmt)).scalar() or 0)
    completed_agent_runs = int((await db.execute(agent_runs_stmt)).scalar() or 0)

    total_queries = policy_queries + chat_queries
    hours_saved = round(
        (resumes_screened * 0.25) + (total_queries * 0.1) + (completed_agent_runs * 0.5),
        1,
    )

    activity_entries: list[dict[str, str]] = []
    for candidate_name, file_name, created_at in (await db.execute(recent_resumes_stmt)).all():
        target = candidate_name or file_name or "Candidate resume"
        activity_entries.append({
            "action": "Resume Screening",
            "detail": f"Parsed and scored {target}",
            "timestamp": created_at.isoformat() if created_at else "",
        })

    for module_name, prompt_text, created_at in (await db.execute(recent_interactions_stmt)).all():
        label = str(module_name or "ai_assistant").replace("_", " ").title()
        snippet = (prompt_text or "").strip().splitlines()[0][:80] if prompt_text else "AI query processed"
        activity_entries.append({
            "action": label,
            "detail": snippet,
            "timestamp": created_at.isoformat() if created_at else "",
        })

    for agent_id, run_status, started_at in (await db.execute(recent_agent_runs_stmt)).all():
        label = str(agent_id or "agent").replace("-", " ").replace("_", " ").title()
        activity_entries.append({
            "action": f"Agent: {label}",
            "detail": f"Execution status: {run_status}",
            "timestamp": started_at.isoformat() if started_at else "",
        })

    activity_entries.sort(key=lambda item: item.get("timestamp", ""), reverse=True)
    recent_activity = activity_entries[:5]

    return APIResponse[dict[str, Any]](
        success=True,
        message="AI dashboard summary retrieved successfully.",
        data={
            "resumes_screened": resumes_screened,
            "policy_queries": policy_queries,
            "chat_queries": chat_queries,
            "risk_alerts": risk_alerts,
            "hours_saved": hours_saved,
            "completed_agent_runs": completed_agent_runs,
            "recent_activity": recent_activity,
            "has_data": any((resumes_screened, total_queries, risk_alerts, completed_agent_runs)),
        },
        errors=None,
    )
