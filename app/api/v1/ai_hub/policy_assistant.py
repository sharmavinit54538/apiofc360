"""AI Hub — Policy Assistant (/api/v1/ai-hub/policy-assistant/*)."""

from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.schemas.ai_hub.policy_assistant import (
    AskPolicyRequest,
    AskPolicyResponse,
    CheckPolicyComplianceRequest,
    CheckPolicyComplianceResponse,
    PolicyAssistantOverview,
    PolicyCitation,
)
from app.schemas.auth import APIResponse
from app.schemas.policy_ai import PolicyChatRequest
from app.services.policy_ai_service import PolicyAIService
from app.services.policy_assistant_access import (
    PolicyAssistantContext,
    require_policy_admin,
    require_policy_assistant_access,
)

router = APIRouter(prefix="/ai-hub/policy-assistant", tags=["AI Hub - Policy Assistant"])


async def get_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> PolicyAIService:
    return PolicyAIService(session=session)


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PolicyAssistantOverview],
    summary="Policy Assistant Overview",
)
async def get_overview(
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_service)],
) -> APIResponse[PolicyAssistantOverview]:
    """Retrieve real indexed policy documents, chunk counts, categories, activity, and history."""
    data = await service.get_overview(ctx=ctx)
    return APIResponse[PolicyAssistantOverview](
        success=True,
        message="Policy assistant overview fetched successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/ask",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AskPolicyResponse],
    summary="Ask Policy Question via RAG",
)
async def ask_policy(
    payload: AskPolicyRequest,
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_service)],
) -> APIResponse[AskPolicyResponse]:
    """Ask an organizational policy question with authorized document retrieval and grounded citations."""
    req = PolicyChatRequest(
        query=payload.question,
        conversation_id=payload.conversation_id,
        category=payload.category,
    )
    chat_resp = await service.process_chat_query(request=req, ctx=ctx)

    citations = [
        PolicyCitation(
            documentTitle=s.document,
            documentId=s.document_id,
            section=s.section,
            page=s.page,
            similarity=float(s.similarity),
        )
        for s in chat_resp.sources
    ]

    data = AskPolicyResponse(
        question=payload.question,
        answer=chat_resp.answer,
        grounded=chat_resp.grounded,
        confidence=chat_resp.confidence,
        conversationId=chat_resp.conversation_id,
        department=payload.department,
        jurisdiction=payload.jurisdiction,
        citations=citations,
        followUpSuggestions=chat_resp.follow_up_questions,
    )
    return APIResponse[AskPolicyResponse](
        success=True,
        message="Policy query answered successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/check-compliance",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CheckPolicyComplianceResponse],
    summary="Check Document Compliance Against Company Policies",
)
async def check_compliance(
    payload: CheckPolicyComplianceRequest,
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_service)],
) -> APIResponse[CheckPolicyComplianceResponse]:
    """Evaluate agreement or policy text strictly against published company policy documents."""
    require_policy_admin(ctx)
    data = await service.check_compliance(payload=payload, ctx=ctx)
    return APIResponse[CheckPolicyComplianceResponse](
        success=True,
        message="Policy compliance verification completed.",
        data=data,
        errors=None,
    )
