"""FastAPI router for AI Policy Assistant endpoints (/api/v1/ai/policy/*)."""

import uuid
from typing import Annotated, Any, Dict, Optional

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.schemas.auth import APIResponse
from app.schemas.policy_ai import (
    PolicyChatRequest,
    PolicyChatResponse,
    PolicyDocumentDetailResponse,
    PolicyDocumentItem,
    PolicyDocumentsResponse,
    PolicyFeedbackRequest,
    PolicyFeedbackResponse,
    PolicyHistoryResponse,
    PolicySearchRequest,
    PolicySearchResponse,
    PolicySuggestionsResponse,
)
from app.services.policy_ai_service import PolicyAIService
from app.services.policy_assistant_access import (
    PolicyAssistantContext,
    require_policy_admin,
    require_policy_assistant_access,
)

router = APIRouter(prefix="/ai/policy", tags=["AI Policy Assistant"])


async def get_policy_ai_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> PolicyAIService:
    return PolicyAIService(session=session)


@router.post(
    "/chat",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PolicyChatResponse],
    summary="Ask AI Policy Assistant Question (RAG)",
)
async def policy_chat(
    payload: PolicyChatRequest,
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_policy_ai_service)],
) -> APIResponse[PolicyChatResponse]:
    """Process user policy question via authorized published RAG retrieval and LLM completion."""
    data = await service.process_chat_query(request=payload, ctx=ctx)
    return APIResponse[PolicyChatResponse](
        success=True,
        message="Answer generated successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/search",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PolicySearchResponse],
    summary="Search Company HR Policies",
)
async def search_policies(
    payload: PolicySearchRequest,
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_policy_ai_service)],
) -> APIResponse[PolicySearchResponse]:
    """Execute hybrid semantic + lexical search across caller-authorized company policies."""
    data = await service.search_policies(request=payload, ctx=ctx)
    return APIResponse[PolicySearchResponse](
        success=True,
        message="Policy search completed successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/suggestions",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PolicySuggestionsResponse],
    summary="Get Grounded Policy Question Suggestions",
)
async def get_policy_suggestions(
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_policy_ai_service)],
) -> APIResponse[PolicySuggestionsResponse]:
    """Retrieve dynamic policy question suggestions derived strictly from company documents & history."""
    data = await service.get_suggestions(ctx=ctx)
    return APIResponse[PolicySuggestionsResponse](
        success=True,
        message="Policy suggestions fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/history",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PolicyHistoryResponse],
    summary="Get Policy Conversation History",
)
async def get_policy_history(
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_policy_ai_service)],
) -> APIResponse[PolicyHistoryResponse]:
    """Retrieve persisted policy chat history for the authenticated user within tenant."""
    data = await service.get_history(ctx=ctx)
    return APIResponse[PolicyHistoryResponse](
        success=True,
        message="Policy chat history fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/history/{conversation_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PolicyHistoryResponse],
    summary="Get Conversation Details",
)
async def get_conversation_detail(
    conversation_id: str,
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_policy_ai_service)],
) -> APIResponse[PolicyHistoryResponse]:
    """Retrieve caller-owned chat logs for a specific conversation ID."""
    data = await service.get_history(ctx=ctx, conversation_id=conversation_id)
    return APIResponse[PolicyHistoryResponse](
        success=True,
        message="Conversation history detail fetched successfully.",
        data=data,
        errors=None,
    )


@router.delete(
    "/history/{conversation_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Delete Conversation History",
)
async def delete_conversation(
    conversation_id: str,
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_policy_ai_service)],
) -> APIResponse[Dict[str, Any]]:
    """Delete caller-owned conversation history log from PostgreSQL."""
    data = await service.delete_history(conversation_id=conversation_id, ctx=ctx)
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Conversation deleted successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/documents",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PolicyDocumentsResponse],
    summary="List Accessible Policy Documents",
)
async def get_policy_documents(
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_policy_ai_service)],
    category: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    search: Optional[str] = Query(None),
) -> APIResponse[PolicyDocumentsResponse]:
    """Retrieve tenant-isolated, role-scoped company HR policy documents."""
    data = await service.get_documents(
        ctx=ctx,
        category=category,
        status_filter=status_filter,
        search=search,
    )
    return APIResponse[PolicyDocumentsResponse](
        success=True,
        message="Policy documents fetched successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/documents",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[PolicyDocumentItem],
    summary="Upload and Index Company Policy Document",
)
async def upload_policy_document(
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_policy_ai_service)],
    title: str = Form(..., min_length=2, max_length=150),
    category: str = Form("GENERAL", min_length=2, max_length=50),
    raw_content: Optional[str] = Form(None),
    version_number: str = Form("1.0"),
    publish: bool = Form(True),
    target_departments: Optional[str] = Form(None, description="Comma-separated department restrictions"),
    target_roles: Optional[str] = Form(None, description="Comma-separated role restrictions"),
    file: UploadFile | None = File(None),
) -> APIResponse[PolicyDocumentItem]:
    """Validate, extract text, store private file (if any), chunk & index policy document (HR Admin only)."""
    require_policy_admin(ctx)
    depts = [d.strip() for d in target_departments.split(",") if d.strip()] if target_departments else []
    roles = [r.strip() for r in target_roles.split(",") if r.strip()] if target_roles else []
    data = await service.upload_policy_file_or_text(
        ctx=ctx,
        title=title,
        category=category,
        raw_content=raw_content,
        file=file,
        version_number=version_number,
        publish=publish,
        target_departments=depts,
        target_roles=roles,
    )
    return APIResponse[PolicyDocumentItem](
        success=True,
        message="Policy document uploaded and indexed successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/document/{document_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PolicyDocumentDetailResponse],
    summary="Preview Specific Policy Document",
)
async def get_policy_document_detail(
    document_id: uuid.UUID,
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_policy_ai_service)],
) -> APIResponse[PolicyDocumentDetailResponse]:
    """Retrieve policy document metadata and extracted content within tenant & audience permissions."""
    data = await service.get_document_detail(document_id=document_id, ctx=ctx)
    return APIResponse[PolicyDocumentDetailResponse](
        success=True,
        message="Policy document detail fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/document/{document_id}/download",
    summary="Download or Preview Authorized Policy File",
)
async def download_policy_document(
    document_id: uuid.UUID,
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_policy_ai_service)],
    download: bool = Query(True, description="Set true for attachment download, false for inline preview"),
):
    """Stream private company policy document or sanitized text safely within tenant scope."""
    file_path, fallback_text, filename, media_type = await service.get_document_download(
        document_id=document_id,
        ctx=ctx,
    )
    disposition = "attachment" if download else "inline"
    headers = {
        "Content-Disposition": f'{disposition}; filename="{filename}"',
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
    }
    if file_path:
        return FileResponse(
            path=file_path,
            filename=filename,
            media_type=media_type,
            headers=headers,
        )
    return Response(
        content=(fallback_text or "").encode("utf-8"),
        media_type=media_type,
        headers=headers,
    )


@router.post(
    "/document/{document_id}/publish",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PolicyDocumentItem],
    summary="Publish Policy Document",
)
async def publish_policy_document(
    document_id: uuid.UUID,
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_policy_ai_service)],
) -> APIResponse[PolicyDocumentItem]:
    """Publish a draft policy document so employees can query it (HR Admin only)."""
    require_policy_admin(ctx)
    data = await service.publish_document(document_id=document_id, ctx=ctx)
    return APIResponse[PolicyDocumentItem](
        success=True,
        message="Policy document published successfully.",
        data=data,
        errors=None,
    )


@router.delete(
    "/document/{document_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Delete Policy Document",
)
async def delete_policy_document(
    document_id: uuid.UUID,
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_policy_ai_service)],
) -> APIResponse[Dict[str, Any]]:
    """Delete a policy document and its indexed chunks (HR Admin only)."""
    require_policy_admin(ctx)
    data = await service.delete_document(document_id=document_id, ctx=ctx)
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Policy document deleted successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/feedback",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PolicyFeedbackResponse],
    summary="Submit AI Answer Feedback",
)
async def submit_policy_feedback(
    payload: PolicyFeedbackRequest,
    ctx: Annotated[PolicyAssistantContext, Depends(require_policy_assistant_access)],
    service: Annotated[PolicyAIService, Depends(get_policy_ai_service)],
) -> APIResponse[PolicyFeedbackResponse]:
    """Save caller feedback rating for a persisted policy Q&A interaction."""
    data = await service.save_feedback(request=payload, ctx=ctx)
    return APIResponse[PolicyFeedbackResponse](
        success=True,
        message="Feedback submitted successfully.",
        data=data,
        errors=None,
    )
