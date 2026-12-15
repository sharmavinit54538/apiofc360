"""FastAPI router for AI Chat Assistant (OFC HR AI) endpoints (/api/v1/ai/chat/*)."""

from __future__ import annotations

import inspect
import uuid
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import OFFICIAL_SUPER_ADMIN_EMAIL, require_employee_or_above
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.schemas.auth import APIResponse
from app.schemas.chat_assistant import (
    AnalyticsQueryPayload,
    ChatAssistantRequest,
    ChatAssistantResponse,
    ChatFeedbackRequest,
    ChatHistoryResponse,
    ChatSuggestionsResponse,
    CreateConversationRequest,
    MessageDeliveryStatusResponse,
    RecommendationsPayload,
    ReportGeneratePayload,
)
from app.services.chat_assistant_service import ChatAssistantService

router = APIRouter(tags=["AI Chat Assistant"])


async def get_chat_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ChatAssistantService:
    return ChatAssistantService(session=session)


def get_company_id_from_claims(claims: dict) -> Optional[uuid.UUID]:
    """Extract and validate company_id from JWT claims enforcing tenant isolation.

    Only an authentic Super Admin without a tenant company_id returns None.
    All tenant users including executives (executive, ceo, cto, cfo, coo, cmo, clo,
    cio, chro, cpo) MUST supply a valid company_id UUID or receive HTTP 403.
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
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid company_id in authentication token.",
        )


def _get_user_uuid_from_claims(claims: dict) -> Optional[uuid.UUID]:
    user_id = claims.get("sub")
    if not user_id:
        return None
    try:
        return uuid.UUID(str(user_id))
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
    "/message",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ChatAssistantResponse],
    summary="Send Message to AI Assistant",
)
@router.post(
    "/query",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ChatAssistantResponse],
    summary="Process Natural Language Chat Query",
)
async def chat_with_assistant(
    request: ChatAssistantRequest,
    claims: Annotated[dict, Depends(require_employee_or_above)],
    service: Annotated[ChatAssistantService, Depends(get_chat_service)],
) -> APIResponse[ChatAssistantResponse]:
    """Process enterprise HRMS natural language user queries with RAG knowledge search, SQL analytics, markdown answers, citations, charts, tables, and follow-up prompts."""
    company_id = get_company_id_from_claims(claims)
    if company_id is not None and getattr(service, "session", None) is not None:
        from app.services.entitlement_service import assert_feature_enabled, increment_ai_usage
        await assert_feature_enabled(service.session, company_id, "ai_copilot")
        await increment_ai_usage(service.session, company_id, delta=1)
    user_uuid = _get_user_uuid_from_claims(claims)
    kwargs: dict[str, Any] = {
        "request": request,
        "company_id": company_id,
        "user_id": user_uuid,
    }
    if _accepts_claims_arg(service.process_chat):
        kwargs["claims"] = claims
    data = await service.process_chat(**kwargs)
    return APIResponse[ChatAssistantResponse](
        success=True,
        message="AI chat response generated successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/stream",
    status_code=status.HTTP_200_OK,
    summary="Stream AI Chat Assistant Response via Server-Sent Events",
)
async def stream_chat_with_assistant(
    http_request: Request,
    request: ChatAssistantRequest,
    claims: Annotated[dict, Depends(require_employee_or_above)],
    service: Annotated[ChatAssistantService, Depends(get_chat_service)],
) -> StreamingResponse:
    """Stream real AI response chunks in real time using Server-Sent Events (SSE)."""
    company_id = get_company_id_from_claims(claims)
    if company_id is not None and getattr(service, "session", None) is not None:
        from app.services.entitlement_service import assert_feature_enabled, increment_ai_usage
        await assert_feature_enabled(service.session, company_id, "ai_copilot")
        await increment_ai_usage(service.session, company_id, delta=1)
    user_uuid = _get_user_uuid_from_claims(claims)
    stream_kwargs: dict[str, Any] = {
        "request": request,
        "company_id": company_id,
        "user_id": user_uuid,
        "is_disconnected": http_request.is_disconnected,
    }
    if _accepts_claims_arg(service.process_chat_stream):
        stream_kwargs["claims"] = claims

    return StreamingResponse(
        service.process_chat_stream(**stream_kwargs),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "Content-Encoding": "identity",
        },
    )


@router.get(
    "/conversations/{conversation_id}/messages/{client_message_id}/status",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[MessageDeliveryStatusResponse],
    summary="Reconcile Chat Message Delivery Status",
)
@router.get(
    "/history/{conversation_id}/messages/{client_message_id}/status",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[MessageDeliveryStatusResponse],
    summary="Reconcile Chat Message Delivery Status (Alias)",
)
async def get_chat_message_status(
    conversation_id: str,
    client_message_id: str,
    claims: Annotated[dict, Depends(require_employee_or_above)],
    service: Annotated[ChatAssistantService, Depends(get_chat_service)],
) -> APIResponse[MessageDeliveryStatusResponse]:
    """Check delivery/completion status of a client-generated message ID before retrying."""
    company_id = get_company_id_from_claims(claims)
    user_id = claims.get("sub")
    data = await service.get_message_status(
        conversation_id=conversation_id,
        client_message_id=client_message_id,
        company_id=company_id,
        user_id=uuid.UUID(user_id) if user_id else None,
    )
    return APIResponse[MessageDeliveryStatusResponse](
        success=True,
        message="Message delivery status fetched successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/conversations/{conversation_id}/cancel",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Cancel Active AI Stream Generation",
)
@router.post(
    "/conversations/{conversation_id}/messages/{client_message_id}/cancel",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Cancel Specific Active AI Stream Generation",
)
async def cancel_chat_generation(
    conversation_id: str,
    claims: Annotated[dict, Depends(require_employee_or_above)],
    service: Annotated[ChatAssistantService, Depends(get_chat_service)],
    client_message_id: Optional[str] = None,
) -> APIResponse[dict]:
    """Signal active streaming generation for this conversation/message to stop cleanly."""
    company_id = get_company_id_from_claims(claims)
    user_id = claims.get("sub")
    data = await service.cancel_message_generation(
        conversation_id=conversation_id,
        client_message_id=client_message_id,
        company_id=company_id,
        user_id=uuid.UUID(user_id) if user_id else None,
    )
    return APIResponse[dict](
        success=True,
        message="Cancellation signal recorded.",
        data=data,
        errors=None,
    )


@router.post(
    "/conversations",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[ChatAssistantResponse],
    summary="Create New Chat Conversation",
)
async def create_chat_conversation(
    claims: Annotated[dict, Depends(require_employee_or_above)],
    service: Annotated[ChatAssistantService, Depends(get_chat_service)],
    payload: Optional[CreateConversationRequest] = Body(None),
) -> APIResponse[ChatAssistantResponse]:
    """Start a new chat conversation with an optional initial prompt or title."""
    company_id = get_company_id_from_claims(claims)
    if company_id is not None and getattr(service, "session", None) is not None:
        from app.services.entitlement_service import assert_feature_enabled, increment_ai_usage
        await assert_feature_enabled(service.session, company_id, "ai_copilot")
        await increment_ai_usage(service.session, company_id, delta=1)
    user_uuid = _get_user_uuid_from_claims(claims)
    if user_uuid is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing user identity in authentication token.",
        )
    conv_id = str(uuid.uuid4())

    init_msg = None
    if payload:
        init_msg = (payload.initial_message or payload.message or payload.query or payload.content or "").strip()

    if init_msg:
        req = ChatAssistantRequest(
            query=init_msg,
            message=init_msg,
            content=init_msg,
            conversation_id=conv_id,
            department_id=payload.department_id if payload else None,
        )
        conv_kwargs: dict[str, Any] = {
            "request": req,
            "company_id": company_id,
            "user_id": user_uuid,
        }
        if _accepts_claims_arg(service.process_chat):
            conv_kwargs["claims"] = claims
        data = await service.process_chat(**conv_kwargs)
        if payload and payload.title:
            # Update conversation title in DB
            from app.models.ai import AIConversation
            from sqlalchemy import select
            stmt = select(AIConversation).where(
                AIConversation.id == uuid.UUID(conv_id),
                AIConversation.company_id == company_id,
            )
            if user_uuid is not None:
                stmt = stmt.where(AIConversation.user_id == user_uuid)
            result = await service.session.execute(stmt)
            conv = result.scalar_one_or_none()
            if conv:
                conv.title = payload.title
                await service.session.commit()
    else:
        title = payload.title if (payload and payload.title) else "New Conversation"
        from app.models.ai import AIConversation
        conversation = AIConversation(
            id=uuid.UUID(conv_id),
            user_id=user_uuid,
            company_id=company_id,
            title=title,
        )
        service.session.add(conversation)
        await service.session.flush()

        greeting = (
            "Hello! I am OFC HR AI, your enterprise HRMS assistant. "
            "How can I assist you with workforce analytics, policies, or HR operations today?"
        )
        from app.models.ai import AIMessage
        greeting_msg = AIMessage(
            conversation_id=conversation.id,
            role="assistant",
            message=greeting,
            message_metadata={"status": "completed"},
        )
        service.session.add(greeting_msg)
        await service.session.commit()

        data = ChatAssistantResponse(
            answer=greeting,
            confidence=1.0,
            sources=[],
            charts=[],
            tables=[],
            followUpQuestions=[
                "Show current workforce overview",
                "What are the open positions?",
                "Show recent hiring activity",
            ],
            follow_up_questions=[
                "Show current workforce overview",
                "What are the open positions?",
                "Show recent hiring activity",
            ],
            conversationId=conv_id,
            conversation_id=conv_id,
        )

    return APIResponse[ChatAssistantResponse](
        success=True,
        message="Conversation created successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/report",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ChatAssistantResponse],
    summary="Generate HR Report via AI Copilot",
)
async def generate_hr_report(
    payload: ReportGeneratePayload,
    claims: Annotated[dict, Depends(require_employee_or_above)],
    service: Annotated[ChatAssistantService, Depends(get_chat_service)],
) -> APIResponse[ChatAssistantResponse]:
    """Generate specialized export-ready HR reports (Attendance, Payroll, Leave, Performance, Recruitment, Compliance)."""
    company_id = get_company_id_from_claims(claims)
    if company_id is not None and getattr(service, "session", None) is not None:
        from app.services.entitlement_service import assert_feature_enabled, increment_ai_usage
        await assert_feature_enabled(service.session, company_id, "ai_copilot")
        await increment_ai_usage(service.session, company_id, delta=1)
    user_uuid = _get_user_uuid_from_claims(claims)
    kwargs: dict[str, Any] = {"payload": payload, "company_id": company_id, "user_id": user_uuid}
    if _accepts_claims_arg(service.generate_hr_report):
        kwargs["claims"] = claims
    data = await service.generate_hr_report(**kwargs)
    return APIResponse[ChatAssistantResponse](
        success=True,
        message="HR report generated successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/analytics",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ChatAssistantResponse],
    summary="Run Workforce Analytics Query",
)
async def run_workforce_analytics(
    payload: AnalyticsQueryPayload,
    claims: Annotated[dict, Depends(require_employee_or_above)],
    service: Annotated[ChatAssistantService, Depends(get_chat_service)],
) -> APIResponse[ChatAssistantResponse]:
    """Analyze headcount, attrition, hiring, productivity, utilization, and overtime metrics."""
    company_id = get_company_id_from_claims(claims)
    if company_id is not None and getattr(service, "session", None) is not None:
        from app.services.entitlement_service import assert_feature_enabled, increment_ai_usage
        await assert_feature_enabled(service.session, company_id, "ai_copilot")
        await increment_ai_usage(service.session, company_id, delta=1)
    user_uuid = _get_user_uuid_from_claims(claims)
    kwargs: dict[str, Any] = {"payload": payload, "company_id": company_id, "user_id": user_uuid}
    if _accepts_claims_arg(service.generate_analytics):
        kwargs["claims"] = claims
    data = await service.generate_analytics(**kwargs)
    return APIResponse[ChatAssistantResponse](
        success=True,
        message="Workforce analytics query completed successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/recommendations",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ChatAssistantResponse],
    summary="Generate AI Copilot Recommendations",
)
async def generate_ai_recommendations(
    payload: RecommendationsPayload,
    claims: Annotated[dict, Depends(require_employee_or_above)],
    service: Annotated[ChatAssistantService, Depends(get_chat_service)],
) -> APIResponse[ChatAssistantResponse]:
    """Generate promotion, retention, hiring, training, and cost optimization recommendations."""
    company_id = get_company_id_from_claims(claims)
    if company_id is not None and getattr(service, "session", None) is not None:
        from app.services.entitlement_service import assert_feature_enabled, increment_ai_usage
        await assert_feature_enabled(service.session, company_id, "ai_copilot")
        await increment_ai_usage(service.session, company_id, delta=1)
    user_uuid = _get_user_uuid_from_claims(claims)
    kwargs: dict[str, Any] = {"payload": payload, "company_id": company_id, "user_id": user_uuid}
    if _accepts_claims_arg(service.generate_recommendations):
        kwargs["claims"] = claims
    data = await service.generate_recommendations(**kwargs)
    return APIResponse[ChatAssistantResponse](
        success=True,
        message="AI recommendations generated successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/history",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ChatHistoryResponse],
    summary="Get Chat Conversation History",
)
@router.get(
    "/conversations",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ChatHistoryResponse],
    summary="List Chat Conversations (Alias)",
)
async def get_chat_history(
    claims: Annotated[dict, Depends(require_employee_or_above)],
    service: Annotated[ChatAssistantService, Depends(get_chat_service)],
) -> APIResponse[ChatHistoryResponse]:
    """Retrieve list of user's past chat conversations."""
    company_id = get_company_id_from_claims(claims)
    user_id = claims.get("sub")
    data = await service.get_history(company_id=company_id, user_id=uuid.UUID(user_id) if user_id else None)
    return APIResponse[ChatHistoryResponse](
        success=True,
        message="Chat history fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/history/{conversation_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ChatAssistantResponse],
    summary="Get Specific Chat Conversation Detail",
)
@router.get(
    "/conversations/{conversation_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ChatAssistantResponse],
    summary="Get Specific Chat Conversation Detail (Alias)",
)
async def get_chat_history_detail(
    conversation_id: str,
    claims: Annotated[dict, Depends(require_employee_or_above)],
    service: Annotated[ChatAssistantService, Depends(get_chat_service)],
) -> APIResponse[ChatAssistantResponse]:
    """Retrieve details and messages of a single chat conversation."""
    company_id = get_company_id_from_claims(claims)
    user_id = claims.get("sub")
    data = await service.get_history_detail(
        conversation_id=conversation_id,
        company_id=company_id,
        user_id=uuid.UUID(user_id) if user_id else None,
    )
    return APIResponse[ChatAssistantResponse](
        success=True,
        message="Conversation detail fetched successfully.",
        data=data,
        errors=None,
    )


@router.delete(
    "/history/{conversation_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Delete Chat Conversation",
)
@router.delete(
    "/conversations/{conversation_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Delete Chat Conversation (Alias)",
)
async def delete_chat_history(
    conversation_id: str,
    claims: Annotated[dict, Depends(require_employee_or_above)],
    service: Annotated[ChatAssistantService, Depends(get_chat_service)],
) -> APIResponse[dict]:
    """Delete a chat conversation history record."""
    company_id = get_company_id_from_claims(claims)
    user_id = claims.get("sub")
    data = await service.delete_history(
        conversation_id=conversation_id,
        company_id=company_id,
        user_id=uuid.UUID(user_id) if user_id else None,
    )
    return APIResponse[dict](
        success=True,
        message="Conversation deleted successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/suggestions",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ChatSuggestionsResponse],
    summary="Get Suggested Copilot Prompts",
)
async def get_chat_suggestions(
    claims: Annotated[dict, Depends(require_employee_or_above)],
    service: Annotated[ChatAssistantService, Depends(get_chat_service)],
) -> APIResponse[ChatSuggestionsResponse]:
    """Retrieve suggested starter prompts, popular queries, and role-based questions."""
    company_id = get_company_id_from_claims(claims)
    kwargs: dict[str, Any] = {"company_id": company_id}
    if _accepts_claims_arg(service.get_suggestions):
        kwargs["claims"] = claims
    data = await service.get_suggestions(**kwargs)
    return APIResponse[ChatSuggestionsResponse](
        success=True,
        message="Chat suggestions fetched successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/feedback",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Submit Chat Response Feedback",
)
async def submit_chat_feedback(
    payload: ChatFeedbackRequest,
    claims: Annotated[dict, Depends(require_employee_or_above)],
    service: Annotated[ChatAssistantService, Depends(get_chat_service)],
) -> APIResponse[dict]:
    """Submit rating and feedback for AI chat answer."""
    company_id = get_company_id_from_claims(claims)
    data = await service.save_feedback(payload=payload)
    return APIResponse[dict](
        success=True,
        message="Feedback saved successfully.",
        data=data,
        errors=None,
    )

