"""FastAPI Router for OFC360 Connect Module containing all 40 required endpoints."""

from __future__ import annotations

import logging
from typing import Annotated, Any
import uuid

from fastapi import (
    APIRouter, Depends, File, Header, HTTPException,
    Query, UploadFile, WebSocket, WebSocketDisconnect, status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException, ForbiddenException, UnauthorizedException
from app.db.database import AsyncSessionLocal, get_db_session
from app.middleware.auth import get_current_user, get_current_user_claims
from app.models.user import User
from app.schemas.connect import (
    AITransformRequest,
    CallInitiateRequest,
    CallSignalRequest,
    CallStatusUpdateRequest,
    ChannelAddMembersRequest,
    ChannelArchiveRequest,
    ChannelCreateRequest,
    ChannelUpdateRequest,
    ConversationCreateRequest,
    MailDispatchRequest,
    MeetingCreateRequest,
    MeetingLeaveRequest,
    MeetingMessageCreateRequest,
    MessagePinRequest,
    MessageReactionRequest,
    PresenceBatchRequest,
    PresenceUpdateRequest,
    SendMessageRequest,
    SoundSettingsUpdateRequest,
    ThreadReplyRequest,
)
from app.services.connect_service import ConnectService
from app.services.connect_ws_manager import get_connect_ws_manager
from app.services.connect_ws_events import normalize_ws_event, get_canonical_signal_type
from app.utils.jwt import decode_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/connect", tags=["OFC360 Connect"])


def resolve_tenant_id(
    claims: dict[str, Any],
    user: User,
    x_company_id: str | None = None,
) -> uuid.UUID:
    """Validate and resolve tenant isolation company UUID."""
    user_company = user.company_id or claims.get("company_id")
    if not user_company:
        raise AppException(
            message="Authenticated user is not assigned to a company.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    user_company_uuid = uuid.UUID(str(user_company))

    if x_company_id and x_company_id.strip():
        try:
            header_uuid = uuid.UUID(x_company_id.strip())
            user_role = getattr(user.role, "value", str(user.role)).lower() if user.role else ""
            if header_uuid != user_company_uuid and user_role != "super_admin":
                logger.warning(
                    "Tenant ID mismatch attempt | user=%s header_tenant=%s user_tenant=%s",
                    user.id, header_uuid, user_company_uuid,
                )
                raise ForbiddenException("Access denied for the requested tenant.")
            return header_uuid
        except ValueError:
            raise AppException(message="Invalid X-Company-ID header.", status_code=status.HTTP_400_BAD_REQUEST)

    return user_company_uuid


# ===========================================================================
# A. USER DISCOVERY & DIRECTORY
# ===========================================================================

@router.get(
    "/colleagues",
    summary="1. User Discovery - List Colleagues",
    description="Fetch colleagues in the company directory with search, department filter, presence filter, and pagination.",
)
async def get_colleagues(
    search: str | None = Query(None, description="Search by name, email, or designation"),
    department: str | None = Query(None, description="Filter by department"),
    presence: str | None = Query(None, description="Filter by presence status: online, away, busy, dnd, offline"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_colleagues(
        company_id=company_id,
        search=search,
        department=department,
        presence_filter=presence,
        page=page,
        limit=limit,
        exclude_user_id=user.id,
    )
    return {
        "success": True,
        "message": "Colleagues retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.get(
    "/search",
    summary="2. Unified Search",
    description="Unified search across people, channels, messages, and files.",
)
async def unified_search(
    q: str = Query(..., min_length=1, description="Search query string"),
    limit: int = Query(10, ge=1, le=50),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.unified_search(
        company_id=company_id,
        user_id=user.id,
        query=q,
        limit=limit,
    )
    return {
        "success": True,
        "message": "Search completed successfully",
        "data": result,
        "errors": None,
    }


# ===========================================================================
# B. DIRECT MESSAGING & CONVERSATIONS
# ===========================================================================

@router.get(
    "/conversations",
    summary="3. Get Conversations",
    description="Fetch all direct conversations for the authenticated user.",
)
async def get_conversations(
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_conversations(company_id=company_id, user_id=user.id)
    return {
        "success": True,
        "message": "Conversations retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/conversations",
    summary="4. Create or Retrieve Direct Conversation",
    description="Idempotently create or retrieve a direct message conversation with target user.",
    status_code=status.HTTP_200_OK,
)
async def create_conversation(
    payload: ConversationCreateRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_or_create_conversation(
        company_id=company_id,
        user=user,
        target_user_id=payload.targetUserId,
    )
    return {
        "success": True,
        "message": "Conversation retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.get(
    "/conversations/{conversationId}/messages",
    summary="5. Get Conversation Messages",
    description="Fetch messages from a conversation with cursor pagination and search.",
)
async def get_conversation_messages(
    conversationId: uuid.UUID,
    search: str | None = Query(None),
    before: uuid.UUID | None = Query(None),
    after: uuid.UUID | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_conversation_messages(
        company_id=company_id,
        user=user,
        conversation_id=conversationId,
        query=search,
        before_id=before,
        after_id=after,
        limit=limit,
    )
    return {
        "success": True,
        "message": "Messages retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/conversations/{conversationId}/messages",
    summary="6. Send Conversation Message",
    description="Send a message (text, attachments, voice) in a conversation.",
    status_code=status.HTTP_201_CREATED,
)
async def send_conversation_message(
    conversationId: uuid.UUID,
    payload: SendMessageRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    attachments_data = [a.model_dump() for a in payload.attachments] if payload.attachments else []
    result = await service.send_conversation_message(
        company_id=company_id,
        user=user,
        conversation_id=conversationId,
        text=payload.text,
        attachments=attachments_data,
        voice_url=payload.voiceUrl,
        voice_duration=payload.voiceDuration,
        reply_to_id=payload.replyToMessageId,
        client_message_id=payload.clientMessageId,
    )
    return {
        "success": True,
        "message": "Message sent successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/conversations/{conversationId}/read",
    summary="6b. Mark Conversation Read",
    description="Update the current user's read cursor for a direct conversation.",
)
async def mark_conversation_read(
    conversationId: uuid.UUID,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.mark_conversation_read(
        company_id=company_id,
        user=user,
        conversation_id=conversationId,
    )
    return {
        "success": True,
        "message": "Conversation marked as read",
        "data": result,
        "errors": None,
    }


@router.post(
    "/messages/{messageId}/reactions",
    summary="7. Toggle Message Reaction",
    description="Add or remove an emoji reaction on a message.",
)
async def toggle_reaction(
    messageId: uuid.UUID,
    payload: MessageReactionRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.toggle_message_reaction(
        company_id=company_id,
        user=user,
        message_id=messageId,
        emoji=payload.emoji,
    )
    return {
        "success": True,
        "message": "Reaction updated successfully",
        "data": result,
        "errors": None,
    }


@router.patch(
    "/messages/{messageId}/pin",
    summary="8. Pin/Unpin Message",
    description="Pin or unpin a message in its conversation or channel.",
)
async def pin_message(
    messageId: uuid.UUID,
    payload: MessagePinRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.toggle_message_pin(
        company_id=company_id,
        user=user,
        message_id=messageId,
        is_pinned=payload.isPinned,
    )
    return {
        "success": True,
        "message": "Message pin status updated",
        "data": result,
        "errors": None,
    }


@router.delete(
    "/messages/{messageId}",
    summary="9. Delete Message",
    description="Soft delete a message (allowed for owner, hr_admin, or super_admin).",
)
async def delete_message(
    messageId: uuid.UUID,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.delete_message(
        company_id=company_id,
        user=user,
        message_id=messageId,
    )
    return {
        "success": True,
        "message": "Message deleted successfully",
        "data": result,
        "errors": None,
    }


@router.get(
    "/messages/{parentMessageId}/thread",
    summary="10. Get Message Thread",
    description="Fetch all replies in a message thread.",
)
async def get_message_thread(
    parentMessageId: uuid.UUID,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_message_thread(
        company_id=company_id,
        user=user,
        parent_message_id=parentMessageId,
    )
    return {
        "success": True,
        "message": "Thread replies retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/messages/{parentMessageId}/thread",
    summary="11. Post Thread Reply",
    description="Post a reply in a message thread.",
    status_code=status.HTTP_201_CREATED,
)
async def post_thread_reply(
    parentMessageId: uuid.UUID,
    payload: ThreadReplyRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    attachments_data = [a.model_dump() for a in payload.attachments] if payload.attachments else []
    result = await service.post_thread_reply(
        company_id=company_id,
        user=user,
        parent_message_id=parentMessageId,
        text=payload.text,
        attachments=attachments_data,
        voice_url=payload.voiceUrl,
        voice_duration=payload.voiceDuration,
        client_message_id=payload.clientMessageId,
    )
    return {
        "success": True,
        "message": "Thread reply posted successfully",
        "data": result,
        "errors": None,
    }


# ===========================================================================
# C. TEAM CHANNELS
# ===========================================================================

@router.get(
    "/channels",
    summary="12. Get Channels",
    description="Fetch team channels with search support.",
)
async def get_channels(
    search: str | None = Query(None, description="Search by channel name"),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_channels(company_id=company_id, user=user, query=search)
    return {
        "success": True,
        "message": "Channels retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/channels",
    summary="13. Create Channel",
    description="Create a new team channel.",
    status_code=status.HTTP_201_CREATED,
)
async def create_channel(
    payload: ChannelCreateRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.create_channel(
        company_id=company_id,
        user=user,
        name=payload.name,
        description=payload.description,
        is_private=payload.isPrivate,
        member_ids=payload.memberIds,
    )
    return {
        "success": True,
        "message": "Channel created successfully",
        "data": result,
        "errors": None,
    }


@router.get(
    "/channels/{channelId}",
    summary="14. Get Channel Details",
    description="Fetch channel details, members, host, and permissions.",
)
async def get_channel_detail(
    channelId: uuid.UUID,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_channel_detail(
        company_id=company_id,
        user=user,
        channel_id=channelId,
    )
    return {
        "success": True,
        "message": "Channel details retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.patch(
    "/channels/{channelId}",
    summary="14b. Update Channel",
    description="Update team channel name, description, privacy, or archive status (Creator, Host, or Admin).",
)
async def update_channel(
    channelId: uuid.UUID,
    payload: ChannelUpdateRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.update_channel(
        company_id=company_id,
        user=user,
        channel_id=channelId,
        name=payload.name,
        description=payload.description,
        is_private=payload.isPrivate,
        is_archived=payload.isArchived,
    )
    return {
        "success": True,
        "message": "Channel updated successfully",
        "data": result,
        "errors": None,
    }


@router.delete(
    "/channels/{channelId}",
    summary="14c. Delete Channel",
    description="Soft delete a team channel (Creator, Host, or Admin).",
)
async def delete_channel(
    channelId: uuid.UUID,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.delete_channel(
        company_id=company_id,
        user=user,
        channel_id=channelId,
    )
    return {
        "success": True,
        "message": "Channel deleted successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/channels/{channelId}/members",
    summary="14d. Add Channel Members",
    description="Add new members to a team channel.",
)
async def add_channel_members(
    channelId: uuid.UUID,
    payload: ChannelAddMembersRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.add_channel_members(
        company_id=company_id,
        user=user,
        channel_id=channelId,
        member_ids=payload.memberIds,
    )
    return {
        "success": True,
        "message": "Members added to channel successfully",
        "data": result,
        "errors": None,
    }


@router.delete(
    "/channels/{channelId}/members/{userId}",
    summary="14e. Remove Channel Member",
    description="Remove a member from a team channel (Self, Creator, Host, or Admin).",
)
async def remove_channel_member(
    channelId: uuid.UUID,
    userId: uuid.UUID,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.remove_channel_member(
        company_id=company_id,
        user=user,
        channel_id=channelId,
        target_user_id=userId,
    )
    return {
        "success": True,
        "message": "Member removed from channel successfully",
        "data": result,
        "errors": None,
    }


@router.get(
    "/channels/{channelId}/messages",
    summary="15. Get Channel Messages",
    description="Fetch messages from a channel with cursor pagination and search.",
)
async def get_channel_messages(
    channelId: uuid.UUID,
    search: str | None = Query(None),
    pinnedOnly: bool = Query(False),
    before: uuid.UUID | None = Query(None),
    after: uuid.UUID | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_channel_messages(
        company_id=company_id,
        user=user,
        channel_id=channelId,
        query=search,
        pinned_only=pinnedOnly,
        before_id=before,
        after_id=after,
        limit=limit,
    )
    return {
        "success": True,
        "message": "Channel messages retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/channels/{channelId}/messages",
    summary="16. Send Channel Message",
    description="Send message to a channel.",
    status_code=status.HTTP_201_CREATED,
)
async def send_channel_message(
    channelId: uuid.UUID,
    payload: SendMessageRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    attachments_data = [a.model_dump() for a in payload.attachments] if payload.attachments else []
    result = await service.send_channel_message(
        company_id=company_id,
        user=user,
        channel_id=channelId,
        text=payload.text,
        attachments=attachments_data,
        voice_url=payload.voiceUrl,
        voice_duration=payload.voiceDuration,
        reply_to_id=payload.replyToMessageId,
        client_message_id=payload.clientMessageId,
    )
    return {
        "success": True,
        "message": "Channel message sent successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/channels/{channelId}/read",
    summary="16b. Mark Channel Read",
    description="Update the current user's read cursor for a team channel.",
)
async def mark_channel_read(
    channelId: uuid.UUID,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.mark_channel_read(
        company_id=company_id,
        user=user,
        channel_id=channelId,
    )
    return {
        "success": True,
        "message": "Channel marked as read",
        "data": result,
        "errors": None,
    }


@router.post(
    "/channels/{channelId}/leave",
    summary="17. Leave Channel",
    description="Leave a team channel.",
)
async def leave_channel(
    channelId: uuid.UUID,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.leave_channel(
        company_id=company_id,
        user=user,
        channel_id=channelId,
    )
    return {
        "success": True,
        "message": "Left channel successfully",
        "data": result,
        "errors": None,
    }


@router.patch(
    "/channels/{channelId}/archive",
    summary="18. Archive Channel",
    description="Archive or unarchive a channel (Creator or Admin).",
)
async def archive_channel(
    channelId: uuid.UUID,
    payload: ChannelArchiveRequest = ChannelArchiveRequest(isArchived=True),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.archive_channel(
        company_id=company_id,
        user=user,
        channel_id=channelId,
        is_archived=payload.isArchived,
    )
    return {
        "success": True,
        "message": "Channel archive status updated",
        "data": result,
        "errors": None,
    }


# ===========================================================================
# D. CALLS & WEBRTC
# ===========================================================================

@router.get(
    "/calls/ice-servers",
    summary="19a. Get ICE Servers",
    description="Fetch WebRTC STUN/TURN server configuration for peer connections.",
)
async def get_ice_servers(
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = service.get_ice_servers()
    return {
        "success": True,
        "message": "ICE servers retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.get(
    "/calls/history",
    summary="19. Get Call History",
    description="Fetch audio and video call history for the authenticated user.",
)
async def get_call_history(
    limit: int = Query(50, ge=1, le=100),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_call_history(company_id=company_id, user=user, limit=limit)
    return {
        "success": True,
        "message": "Call history retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.get(
    "/calls/{callId}",
    summary="20a. Get Call Details",
    description="Fetch call session details, duration, timestamps, and participants.",
)
async def get_call_detail(
    callId: uuid.UUID,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_call_detail(
        company_id=company_id,
        user=user,
        call_id=callId,
    )
    return {
        "success": True,
        "message": "Call details retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/calls/initiate",
    summary="20. Initiate Call",
    description="Initiate an audio or video call session with target user.",
    status_code=status.HTTP_201_CREATED,
)
async def initiate_call(
    payload: CallInitiateRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.initiate_call(
        company_id=company_id,
        user=user,
        target_user_id=payload.targetUserId,
        call_type=payload.type,
        sdp_offer=payload.sdpOffer,
    )
    return {
        "success": True,
        "message": "Call initiated successfully",
        "data": result,
        "errors": None,
    }


@router.patch(
    "/calls/{callId}/status",
    summary="21. Update Call Status",
    description="Update call status: connected, rejected, ended, missed, failed.",
)
async def update_call_status(
    callId: uuid.UUID,
    payload: CallStatusUpdateRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.update_call_status(
        company_id=company_id,
        user=user,
        call_id=callId,
        new_status=payload.status,
    )
    return {
        "success": True,
        "message": "Call status updated successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/calls/{callId}/signal",
    summary="22. WebRTC Signaling Relay",
    description="Relay WebRTC signaling packets (offer, answer, ICE candidate) via server without passing media.",
)
async def call_signal(
    callId: uuid.UUID,
    payload: CallSignalRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.handle_call_signal(
        company_id=company_id,
        user=user,
        call_id=callId,
        signal_type=payload.type,
        payload=payload.payload,
        target_user_id=payload.targetUserId,
    )
    return {
        "success": True,
        "message": "Signal relayed successfully",
        "data": result,
        "errors": None,
    }


# =========================================================================
# E. VIDEO MEETINGS
# =========================================================================

@router.get(
    "/meetings",
    summary="23. Get Meetings",
    description="Fetch upcoming, live, and past video meetings for current user.",
)
async def get_meetings(
    status_filter: str | None = Query(None, alias="status"),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_meetings(company_id=company_id, user=user, status_filter=status_filter)
    return {
        "success": True,
        "message": "Meetings retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/meetings",
    summary="24. Create Meeting",
    description="Create an instant or scheduled video meeting with participant controls.",
    status_code=status.HTTP_201_CREATED,
)
async def create_meeting(
    payload: MeetingCreateRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.create_meeting(
        company_id=company_id,
        user=user,
        title=payload.title,
        description=payload.description,
        meeting_type=payload.type,
        start_time=payload.startTime,
        duration_minutes=payload.duration,
        participant_ids=payload.participantIds,
        allow_screen_share=payload.allowScreenShare,
        allow_microphone=payload.allowMicrophone,
        allow_camera=payload.allowCamera,
        is_private=payload.isPrivate,
    )
    return {
        "success": True,
        "message": "Meeting created successfully",
        "data": result,
        "errors": None,
    }


@router.get(
    "/meetings/{meetingId}",
    summary="25. Get Meeting Details",
    description="Fetch meeting details, participants, permissions, and host info.",
)
async def get_meeting_detail(
    meetingId: uuid.UUID,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_meeting_detail(
        company_id=company_id,
        user=user,
        meeting_id=meetingId,
    )
    return {
        "success": True,
        "message": "Meeting details retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/meetings/{meetingId}/join",
    summary="26. Join Meeting",
    description="Join a video meeting as a participant.",
)
async def join_meeting(
    meetingId: uuid.UUID,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.join_meeting(
        company_id=company_id,
        user=user,
        meeting_id=meetingId,
    )
    return {
        "success": True,
        "message": "Joined meeting successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/meetings/{meetingId}/leave",
    summary="27. Leave Meeting",
    description="Leave meeting or end meeting for everyone (host only).",
)
async def leave_meeting(
    meetingId: uuid.UUID,
    payload: MeetingLeaveRequest = MeetingLeaveRequest(endForEveryone=False),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.leave_meeting(
        company_id=company_id,
        user=user,
        meeting_id=meetingId,
        end_for_everyone=payload.endForEveryone,
    )
    return {
        "success": True,
        "message": "Meeting status updated",
        "data": result,
        "errors": None,
    }


@router.post(
    "/meetings/{meetingId}/messages",
    summary="28. Send Meeting Message",
    description="Send chat message inside a meeting.",
    status_code=status.HTTP_201_CREATED,
)
async def send_meeting_message(
    meetingId: uuid.UUID,
    payload: MeetingMessageCreateRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.send_meeting_message(
        company_id=company_id,
        user=user,
        meeting_id=meetingId,
        content=payload.message,
    )
    return {
        "success": True,
        "message": "Meeting message sent successfully",
        "data": result,
        "errors": None,
    }


# =========================================================================
# F. SHARED FILES
# =========================================================================

@router.get(
    "/files",
    summary="29. Get Shared Files",
    description="Fetch shared files with filtering (all, shared_with_me, shared_by_me, recent, images, videos, documents, spreadsheets) and search.",
)
async def get_shared_files(
    filter: str = Query("all", description="all, shared_by_me, images, videos, documents, spreadsheets"),
    search: str | None = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_shared_files(
        company_id=company_id,
        user=user,
        filter_type=filter,
        search=search,
        page=page,
        limit=limit,
    )
    return {
        "success": True,
        "message": "Shared files retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/files/upload",
    summary="30. Upload Shared File",
    description="Upload a shared file (multipart/form-data) with validation of type, size, and tenant.",
    status_code=status.HTTP_201_CREATED,
)
async def upload_shared_file(
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.upload_shared_file(
        company_id=company_id,
        user=user,
        file=file,
    )
    return {
        "success": True,
        "message": "File uploaded successfully",
        "data": result,
        "errors": None,
    }


@router.delete(
    "/files/{fileId}",
    summary="31. Delete Shared File",
    description="Delete a shared file (Uploader or Admin).",
)
async def delete_shared_file(
    fileId: uuid.UUID,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.delete_shared_file(
        company_id=company_id,
        user=user,
        file_id=fileId,
    )
    return {
        "success": True,
        "message": "File deleted successfully",
        "data": result,
        "errors": None,
    }


# =========================================================================
# G. PRESENCE
# =========================================================================

@router.put(
    "/presence",
    summary="32. Update User Presence",
    description="Update user presence status (online, away, busy, dnd, offline) and optional custom status.",
)
async def update_presence(
    payload: PresenceUpdateRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.update_presence(
        company_id=company_id,
        user=user,
        pres_status=payload.status,
        custom_status=payload.customStatus,
    )
    return {
        "success": True,
        "message": "Presence updated successfully",
        "data": result,
        "errors": None,
    }


@router.post(
    "/presence/batch",
    summary="33. Batch Presence Lookup",
    description="Fetch real-time presence indicators for multiple users.",
)
async def batch_presence(
    payload: PresenceBatchRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_batch_presence(
        company_id=company_id,
        user_ids=payload.userIds,
    )
    return {
        "success": True,
        "message": "Presence batch retrieved successfully",
        "data": result,
        "errors": None,
    }


# =========================================================================
# H. NOTIFICATIONS
# =========================================================================

@router.get(
    "/notifications",
    summary="34. Get Notifications",
    description="Fetch notifications for current user with unread filter.",
)
async def get_notifications(
    unreadOnly: bool = Query(False),
    type: str | None = Query(None, description="message, mention, call, meeting, file, channel"),
    limit: int = Query(50, ge=1, le=100),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_notifications(
        company_id=company_id,
        user=user,
        unread_only=unreadOnly,
        limit=limit,
        notification_type=type,
    )
    return {
        "success": True,
        "message": "Notifications retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.patch(
    "/notifications/{notificationId}/read",
    summary="35. Mark Notification as Read",
    description="Mark a notification as read.",
)
async def mark_notification_read(
    notificationId: uuid.UUID,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.mark_notification_read(
        company_id=company_id,
        user=user,
        notification_id=notificationId,
    )
    return {
        "success": True,
        "message": "Notification marked as read",
        "data": result,
        "errors": None,
    }


@router.delete(
    "/notifications",
    summary="36. Clear Notifications",
    description="Clear all notifications for the current user.",
)
async def clear_notifications(
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.delete_notifications(company_id=company_id, user=user)
    return {
        "success": True,
        "message": "Notifications cleared successfully",
        "data": result,
        "errors": None,
    }


# =========================================================================
# I. SOUND SETTINGS
# =========================================================================

@router.get(
    "/settings/sound",
    summary="37. Get Sound Settings",
    description="Fetch audio feedback, master volume, and notification tone settings.",
)
async def get_sound_settings(
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.get_sound_settings(company_id=company_id, user=user)
    return {
        "success": True,
        "message": "Sound settings retrieved successfully",
        "data": result,
        "errors": None,
    }


@router.put(
    "/settings/sound",
    summary="38. Update Sound Settings",
    description="Persist user sound settings.",
)
async def update_sound_settings(
    payload: SoundSettingsUpdateRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.update_sound_settings(
        company_id=company_id,
        user=user,
        master_volume=payload.masterVolume,
        is_muted=payload.isMuted,
        incoming_call_chime=payload.incomingCallChime,
        outgoing_call_chime=payload.outgoingCallChime,
        message_chime=payload.messageChime,
        mention_chime=payload.mentionChime,
        meeting_chime=payload.meetingChime,
        ringtone=payload.ringtone,
        notification_tone=payload.notificationTone,
    )
    return {
        "success": True,
        "message": "Sound settings updated successfully",
        "data": result,
        "errors": None,
    }


# =========================================================================
# J. AI COPILOT
# =========================================================================

@router.post(
    "/ai/transform",
    summary="39. AI Communication Copilot Transform",
    description="Transform text: professional, generate_reply, tone (friendly, diplomatic, urgent), shorten, expand, summarize.",
)
async def ai_transform(
    payload: AITransformRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    result = await service.transform_ai(
        text=payload.text,
        action=payload.action,
        tone=payload.tone,
        context=payload.context,
    )
    return {
        "success": True,
        "message": "AI transformation completed successfully",
        "data": result,
        "errors": None,
    }


# =========================================================================
# K. MAIL DISPATCH
# =========================================================================

@router.post(
    "/mail/dispatch",
    summary="40. Connect Mail Dispatch",
    description="Send email with authenticated user identity and recipient validation.",
)
async def mail_dispatch(
    payload: MailDispatchRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    x_company_id: str | None = Header(None, alias="X-Company-ID"),
):
    company_id = resolve_tenant_id(claims, user, x_company_id)
    service = ConnectService(db)
    attachments_data = [a.model_dump() for a in payload.attachments] if payload.attachments else []
    result = await service.dispatch_mail(
        company_id=company_id,
        user=user,
        to=[str(e) for e in payload.to],
        subject=payload.subject,
        body=payload.body,
        cc=[str(e) for e in payload.cc] if payload.cc else None,
        bcc=[str(e) for e in payload.bcc] if payload.bcc else None,
        attachments=attachments_data,
    )
    return {
        "success": True,
        "message": "Mail dispatched successfully",
        "data": result,
        "errors": None,
    }


# =========================================================================
# REAL-TIME WEBSOCKET ENDPOINT
# =========================================================================

async def _authorize_ws_room_access(
    room_id: str,
    user_id: uuid.UUID,
    company_id: uuid.UUID,
    role_hint: str = "",
) -> bool:
    """Validate that the connected user is authorized for the requested room within their tenant."""
    raw_room = str(room_id or "").strip()
    if ":" not in raw_room:
        return False
    prefix, target_raw = raw_room.split(":", 1)
    try:
        target_uuid = uuid.UUID(target_raw.strip())
    except ValueError:
        return False

    from app.repositories.connect_repository import ConnectRepository

    is_admin = role_hint.lower() in {"hr_admin", "it_admin"}
    async with AsyncSessionLocal() as session:
        repo = ConnectRepository(session)
        if prefix == "channel":
            ch = await repo.get_channel_by_id(target_uuid, company_id)
            if not ch:
                return False
            if not ch.is_private:
                return True
            if any(getattr(m, "user_id", None) == user_id for m in (ch.members or [])):
                return True
            return is_admin
        if prefix in ("conversation", "dm"):
            is_member = await repo.is_user_in_conversation(target_uuid, user_id, company_id)
            return bool(is_member or is_admin)
        if prefix == "meeting":
            meeting = await repo.get_meeting_by_id(target_uuid, company_id)
            return bool(meeting)
    return False


_WS_HANDSHAKE_WINDOW_SECONDS = 60
_WS_HANDSHAKE_MAX_ATTEMPTS = 30
_WS_MAX_SOCKETS_PER_USER = 10
_ws_handshake_buckets: dict[str, list[float]] = {}


def _ws_handshake_allowed(key: str) -> bool:
    """Bounded per-key sliding-window guard to stop continuous WS reconnect storms."""
    import time

    now = time.monotonic()
    cutoff = now - _WS_HANDSHAKE_WINDOW_SECONDS
    if len(_ws_handshake_buckets) > 5000:
        stale = [k for k, vals in _ws_handshake_buckets.items() if not vals or vals[-1] <= cutoff]
        for k in stale:
            _ws_handshake_buckets.pop(k, None)

    timestamps = [ts for ts in _ws_handshake_buckets.get(key, []) if ts > cutoff]
    if len(timestamps) >= _WS_HANDSHAKE_MAX_ATTEMPTS:
        _ws_handshake_buckets[key] = timestamps
        return False
    timestamps.append(now)
    _ws_handshake_buckets[key] = timestamps
    return True


def _is_allowed_ws_origin(origin: str | None) -> bool:
    """Validate WebSocket Origin header against configured allowed origins to prevent CSWSH."""
    if not origin:
        return True
    from app.core.config import settings

    allowed = set(settings.CORS_ORIGINS + settings.BACKEND_CORS_ORIGINS + settings.ALLOWED_ORIGINS)
    if settings.ENVIRONMENT.lower() not in {"production", "prod", "staging"}:
        allowed.update(settings.DEV_CORS_ORIGINS)
    normalized_origin = origin.strip().rstrip("/").lower()
    return any(str(a).strip().rstrip("/").lower() == normalized_origin for a in allowed if a)


@router.websocket("/ws")
async def connect_websocket(
    websocket: WebSocket,
    token: str | None = Query(None, description="Deprecated: Use Authorization header or Sec-WebSocket-Protocol instead"),
):
    """WebSocket endpoint for Connect real-time events, typing indicators, presence, and WebRTC signaling.
    
    Authentication priority:
    1. Authorization: Bearer <token> header (recommended)
    2. Sec-WebSocket-Protocol: bearer, <token> (browser WebSocket API) or Bearer <token>
    3. Query parameter ?token=... (deprecated, not recommended for production)
    """
    origin = websocket.headers.get("origin") or websocket.headers.get("Origin")
    if not _is_allowed_ws_origin(origin):
        logger.warning("WebSocket connection rejected due to disallowed origin: %s", origin)
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Origin not allowed.")
        return

    auth_token = None
    selected_subprotocol: str | None = None

    # 1. Check Authorization header (standard approach)
    auth_header = websocket.headers.get("authorization") or websocket.headers.get("Authorization")
    if auth_header and auth_header.strip().lower().startswith("bearer "):
        auth_token = auth_header.strip().split(" ", 1)[1].strip()

    # 2. Check Sec-WebSocket-Protocol header (browser WebSocket API)
    if not auth_token:
        protocol_header = websocket.headers.get("sec-websocket-protocol") or websocket.headers.get("Sec-WebSocket-Protocol")
        if protocol_header:
            protocols = [p.strip() for p in protocol_header.split(",") if p.strip()]
            if len(protocols) >= 2 and protocols[0].lower() == "bearer":
                auth_token = protocols[1]
                selected_subprotocol = protocols[0]
            elif len(protocols) == 1 and protocols[0].lower().startswith("bearer "):
                auth_token = protocols[0].split(" ", 1)[1].strip()
                selected_subprotocol = protocols[0]

    # 3. Fallback to query parameter (deprecated, log warning in production)
    if not auth_token and token:
        from app.core.config import settings
        if settings.ENVIRONMENT.lower() in {"production", "prod", "staging"}:
            logger.warning("WebSocket authentication via query parameter is deprecated and insecure. Use Authorization header.")
        auth_token = token

    if not auth_token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Authentication token required.")
        return

    try:
        claims = decode_token(auth_token)
        if str(claims.get("type") or "").lower() != "access":
            raise ValueError("Invalid token type")
        user_id = uuid.UUID(str(claims.get("sub")))
        company_id = uuid.UUID(str(claims.get("company_id")))
    except Exception as e:
        logger.warning("WebSocket token verification failed: %s", type(e).__name__)
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid token.")
        return

    # Verify token has not been blacklisted or user-revoked
    try:
        from app.core.redis_client import redis_client

        is_blacklisted, revoked_before = await redis_client.check_token_state(auth_token, str(user_id))
        if is_blacklisted:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Token has been revoked.")
            return
        if revoked_before is not None:
            token_iat = int(claims.get("iat") or 0)
            if token_iat < revoked_before:
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Session expired.")
                return
    except Exception as rev_err:
        logger.debug("WebSocket token revocation check notice: %s", rev_err)

    user_role_claim = str(claims.get("role") or "")
    user_display_name = str(claims.get("name") or "")

    # Verify user is active, not deleted, and belongs to the token's tenant
    try:
        async with AsyncSessionLocal() as session:
            db_user = await session.get(User, user_id)
            if db_user is None or getattr(db_user, "is_deleted", False):
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Account not found.")
                return
            if not getattr(db_user, "is_active", True):
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Account is inactive.")
                return
            acc_status = str(getattr(db_user, "account_status", "") or "").upper()
            if acc_status in {"SUSPENDED", "DEACTIVATED", "INACTIVE", "TERMINATED", "EXITED"}:
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Account is inactive.")
                return
            if db_user.company_id is not None and db_user.company_id != company_id:
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Tenant mismatch.")
                return
            db_role = getattr(db_user.role, "value", str(db_user.role)) if getattr(db_user, "role", None) else ""
            if db_role:
                user_role_claim = db_role
            if getattr(db_user, "name", None):
                user_display_name = str(db_user.name)
    except Exception as db_err:
        logger.warning("WebSocket user status check error: %s", db_err)
        from app.core.config import settings
        if settings.is_production:
            await websocket.close(code=status.WS_1013_TRY_AGAIN_LATER, reason="Service temporarily unavailable. Retry with backoff.")
            return

    client_host = websocket.client.host if websocket.client else "unknown"
    if not _ws_handshake_allowed(f"ws:{user_id}:{client_host}"):
        logger.warning("WEBSOCKET_RECONNECT_THROTTLED | user_id=%s client=%s", user_id, client_host)
        await websocket.close(
            code=status.WS_1013_TRY_AGAIN_LATER,
            reason="Too many reconnect attempts; apply bounded exponential backoff with jitter.",
        )
        return

    ws_manager = get_connect_ws_manager()
    if ws_manager.get_active_socket_count(user_id) >= _WS_MAX_SOCKETS_PER_USER:
        logger.warning("WEBSOCKET_SOCKET_LIMIT | user_id=%s", user_id)
        await websocket.close(
            code=status.WS_1013_TRY_AGAIN_LATER,
            reason="Maximum concurrent WebSocket connections exceeded.",
        )
        return

    if selected_subprotocol:
        await websocket.accept(subprotocol=selected_subprotocol)
    else:
        await websocket.accept()
    await ws_manager.connect(websocket, user_id, company_id)
    await websocket.send_json({
        "type": "connection.established",
        "event": "connection.established",
        "user_id": str(user_id),
        "company_id": str(company_id),
        "reconnect_policy": {
            "initial_delay_ms": 1000,
            "max_delay_ms": 30000,
            "multiplier": 2,
            "jitter": "full",
            "max_attempts": 10,
        },
    })

    try:
        while True:
            try:
                raw_text = await websocket.receive_text()
                if len(raw_text.encode("utf-8")) > 65536:
                    await websocket.send_json({
                        "type": "error",
                        "event": "error",
                        "code": "PAYLOAD_TOO_LARGE",
                        "message": "WebSocket payload exceeds maximum allowed size (64 KB).",
                        "success": False,
                    })
                    continue
                import json as _json
                data = _json.loads(raw_text)
            except Exception:
                try:
                    await websocket.send_json({
                        "type": "error",
                        "event": "error",
                        "code": "INVALID_JSON",
                        "message": "Invalid JSON frame received.",
                        "success": False,
                    })
                except Exception:
                    break
                continue

            if not isinstance(data, dict):
                continue

            # Support both { event: "...", data: {...} } and { type: "...", ... } formats
            event = data.get("event") or data.get("type")
            payload = data.get("data") if isinstance(data.get("data"), dict) else data
            if not isinstance(payload, dict):
                payload = {}

            if not event:
                continue

            event_str = str(event).strip().lower()

            if event_str == "ping":
                await websocket.send_json({"type": "pong", "event": "pong", "timestamp": data.get("timestamp")})

            elif event_str == "join_room":
                room_id = payload.get("room_id") or payload.get("roomId")
                if room_id:
                    allowed = False
                    try:
                        allowed = await _authorize_ws_room_access(
                            str(room_id),
                            user_id,
                            company_id,
                            role_hint=user_role_claim,
                        )
                    except Exception as auth_err:
                        logger.warning("WS join_room auth check error for %s: %s", room_id, auth_err)
                    if not allowed:
                        await websocket.send_json({
                            "type": "error",
                            "event": "error",
                            "code": "FORBIDDEN_ROOM",
                            "message": "You do not have permission to join this room.",
                            "room_id": str(room_id),
                            "success": False,
                        })
                        continue
                    await ws_manager.join_room(user_id, str(room_id))
                    await websocket.send_json({"type": "room_joined", "event": "room_joined", "data": {"room_id": str(room_id)}})

            elif event_str == "leave_room":
                room_id = payload.get("room_id") or payload.get("roomId")
                if room_id:
                    await ws_manager.leave_room(user_id, str(room_id))
                    await websocket.send_json({"type": "room_left", "event": "room_left", "data": {"room_id": str(room_id)}})

            elif event_str == "typing":
                target_room = payload.get("room_id") or payload.get("roomId")
                channel_raw = payload.get("channel_id") or payload.get("channelId")
                conv_raw = payload.get("conversation_id") or payload.get("conversationId")
                target_user = payload.get("target_user_id") or payload.get("targetUserId")
                is_typing = bool(payload.get("is_typing") if "is_typing" in payload else payload.get("isTyping", True))

                if not user_display_name:
                    try:
                        async with AsyncSessionLocal() as session:
                            db_user = await session.get(User, user_id)
                            if db_user and getattr(db_user, "name", None):
                                user_display_name = str(db_user.name)
                    except Exception:
                        pass

                typing_data: dict[str, Any] = {
                    "user_id": str(user_id),
                    "user_name": user_display_name or "Colleague",
                    "is_typing": is_typing,
                }
                if channel_raw:
                    typing_data["channel_id"] = str(channel_raw)
                if conv_raw:
                    typing_data["conversation_id"] = str(conv_raw)

                try:
                    if channel_raw:
                        chan_uuid = uuid.UUID(str(channel_raw))
                        async with AsyncSessionLocal() as session:
                            service = ConnectService(session, ws_manager=ws_manager)
                            ch = await service.repo.get_channel_by_id(chan_uuid, company_id)
                            if ch and (not ch.is_private or any(m.user_id == user_id for m in (ch.members or [])) or user_role_claim.lower() in {"super_admin", "hr_admin", "it_admin"}):
                                m_ids = [m.user_id for m in (ch.members or []) if getattr(m, "user_id", None)]
                                await ws_manager.send_to_channel_recipients(
                                    channel_id=chan_uuid,
                                    company_id=company_id,
                                    event="typing.indicator",
                                    data=typing_data,
                                    is_private=bool(ch.is_private),
                                    member_user_ids=m_ids,
                                    exclude_user_id=user_id,
                                )
                    elif conv_raw:
                        conv_uuid = uuid.UUID(str(conv_raw))
                        async with AsyncSessionLocal() as session:
                            service = ConnectService(session, ws_manager=ws_manager)
                            conv = await service.repo.get_conversation_by_id(conv_uuid, company_id)
                            if conv and any(p.user_id == user_id for p in (conv.participants or [])):
                                p_ids = [p.user_id for p in conv.participants if getattr(p, "user_id", None)]
                                await ws_manager.send_to_users(
                                    user_ids=p_ids,
                                    company_id=company_id,
                                    event="typing.indicator",
                                    data=typing_data,
                                    exclude_user_id=user_id,
                                )
                    elif target_room:
                        allowed = await _authorize_ws_room_access(
                            str(target_room),
                            user_id,
                            company_id,
                            role_hint=user_role_claim,
                        )
                        if allowed:
                            await ws_manager.send_to_room(
                                str(target_room),
                                company_id,
                                "typing.indicator",
                                typing_data,
                                exclude_user_id=user_id,
                            )
                    elif target_user:
                        target_uuid = uuid.UUID(str(target_user))
                        await ws_manager.send_to_user(target_uuid, company_id, "typing.indicator", typing_data)
                except Exception as typing_err:
                    logger.debug("Ignoring malformed typing event: %s", typing_err)

            elif event_str in ("call:start", "call:initiate", "start_call", "initiate_call", "call.start", "call.initiate"):
                # Use canonical normalizer for call invite
                normalized = normalize_ws_event(event_str, payload)
                callee_id_raw = normalized.payload.get("receiver_id") or payload.get("receiver_id") or payload.get("receiverId") or payload.get("callee_id") or payload.get("calleeId") or payload.get("target_user_id") or payload.get("targetUserId")
                call_type = normalized.payload.get("call_type") or payload.get("call_type") or payload.get("callType") or payload.get("type") or "audio"
                sdp_offer = normalized.payload.get("sdp_offer") or payload.get("sdp_offer") or payload.get("sdpOffer") or payload.get("offer")
                if not callee_id_raw:
                    await websocket.send_json({
                        "type": "error",
                        "event": "error",
                        "code": "INVALID_PARAMETERS",
                        "message": "Receiver ID is required to initiate a call.",
                        "success": False,
                    })
                    continue

                try:
                    callee_uuid = uuid.UUID(str(callee_id_raw))
                except ValueError:
                    await websocket.send_json({
                        "type": "error",
                        "event": "error",
                        "code": "INVALID_USER_ID",
                        "message": "Invalid receiver ID format.",
                        "success": False,
                    })
                    continue

                from app.core.redis_client import redis_client
                if not ws_manager.is_online(callee_uuid) and not getattr(redis_client, "is_connected", False):
                    logger.info("CALL_INCOMING_DELIVERY_FAILED | receiver_offline | caller_id=%s receiver_id=%s", user_id, callee_uuid)
                    await websocket.send_json({
                        "type": "error",
                        "event": "error",
                        "code": "USER_OFFLINE",
                        "message": "The user is currently offline.",
                        "success": False,
                        "receiver_id": str(callee_uuid),
                    })
                    continue

                try:
                    async with AsyncSessionLocal() as session:
                        user_obj = await session.get(User, user_id)
                        if not user_obj:
                            user_obj = User(id=user_id, name="Caller", email="", company_id=company_id)
                        service = ConnectService(session)
                        call_res = await service.initiate_call(
                            company_id=company_id,
                            user=user_obj,
                            target_user_id=callee_uuid,
                            call_type=str(call_type).lower(),
                            sdp_offer=sdp_offer,
                        )
                        await websocket.send_json({
                            "type": "call:started",
                            "event": "call:started",
                            "call_id": str(call_res.get("id")),
                            "callId": str(call_res.get("id")),
                            "caller_id": str(user_id),
                            "receiver_id": str(callee_uuid),
                            "call_type": str(call_type).lower(),
                            "status": "ringing",
                            "success": True,
                            "data": call_res,
                        })
                except Exception as e:
                    logger.warning("Failed to initiate call via WS: %s", e)
                    await websocket.send_json({
                        "type": "error",
                        "event": "error",
                        "code": getattr(e, "code", "CALL_INITIATION_FAILED"),
                        "message": getattr(e, "message", str(e)),
                        "success": False,
                    })

            elif event_str in ("call:accept", "call:accepted", "call.accept", "call.accepted"):
                normalized = normalize_ws_event(event_str, payload)
                call_id_raw = normalized.payload.get("call_id") or payload.get("call_id") or payload.get("callId") or payload.get("id")
                if not call_id_raw:
                    continue
                try:
                    call_uuid = uuid.UUID(str(call_id_raw))
                    async with AsyncSessionLocal() as session:
                        user_obj = await session.get(User, user_id)
                        if not user_obj:
                            user_obj = User(id=user_id, name="Callee", email="", company_id=company_id)
                        service = ConnectService(session)
                        res = await service.update_call_status(
                            company_id=company_id,
                            user=user_obj,
                            call_id=call_uuid,
                            new_status="connected",
                        )
                        await websocket.send_json({
                            "type": "call:accepted",
                            "event": "call:accepted",
                            "call_id": str(call_uuid),
                            "callId": str(call_uuid),
                            "status": "connected",
                            "success": True,
                            "data": res,
                        })
                except Exception as e:
                    logger.warning("Failed to accept call via WS: %s", e)
                    await websocket.send_json({
                        "type": "error",
                        "event": "error",
                        "code": getattr(e, "code", "CALL_ACCEPT_FAILED"),
                        "message": getattr(e, "message", str(e)),
                        "call_id": str(call_id_raw),
                        "success": False,
                    })

            elif event_str in ("call:reject", "call:rejected", "call.reject", "call.rejected"):
                normalized = normalize_ws_event(event_str, payload)
                call_id_raw = normalized.payload.get("call_id") or payload.get("call_id") or payload.get("callId") or payload.get("id")
                if not call_id_raw:
                    continue
                try:
                    call_uuid = uuid.UUID(str(call_id_raw))
                    async with AsyncSessionLocal() as session:
                        user_obj = await session.get(User, user_id)
                        if not user_obj:
                            user_obj = User(id=user_id, name="Callee", email="", company_id=company_id)
                        service = ConnectService(session)
                        res = await service.update_call_status(
                            company_id=company_id,
                            user=user_obj,
                            call_id=call_uuid,
                            new_status="rejected",
                        )
                        await websocket.send_json({
                            "type": "call:rejected",
                            "event": "call:rejected",
                            "call_id": str(call_uuid),
                            "callId": str(call_uuid),
                            "status": "rejected",
                            "success": True,
                            "data": res,
                        })
                except Exception as e:
                    logger.warning("Failed to reject call via WS: %s", e)
                    await websocket.send_json({
                        "type": "error",
                        "event": "error",
                        "code": getattr(e, "code", "CALL_REJECT_FAILED"),
                        "message": getattr(e, "message", str(e)),
                        "call_id": str(call_id_raw),
                        "success": False,
                    })

            elif event_str in ("call:cancel", "call:cancelled", "call.cancel", "call.cancelled"):
                normalized = normalize_ws_event(event_str, payload)
                call_id_raw = normalized.payload.get("call_id") or payload.get("call_id") or payload.get("callId") or payload.get("id")
                if not call_id_raw:
                    continue
                try:
                    call_uuid = uuid.UUID(str(call_id_raw))
                    async with AsyncSessionLocal() as session:
                        user_obj = await session.get(User, user_id)
                        if not user_obj:
                            user_obj = User(id=user_id, name="Caller", email="", company_id=company_id)
                        service = ConnectService(session)
                        res = await service.update_call_status(
                            company_id=company_id,
                            user=user_obj,
                            call_id=call_uuid,
                            new_status="cancelled",
                        )
                        await websocket.send_json({
                            "type": "call:cancelled",
                            "event": "call:cancelled",
                            "call_id": str(call_uuid),
                            "callId": str(call_uuid),
                            "status": "cancelled",
                            "success": True,
                            "data": res,
                        })
                except Exception as e:
                    logger.warning("Failed to cancel call via WS: %s", e)
                    await websocket.send_json({
                        "type": "error",
                        "event": "error",
                        "code": getattr(e, "code", "CALL_CANCEL_FAILED"),
                        "message": getattr(e, "message", str(e)),
                        "call_id": str(call_id_raw),
                        "success": False,
                    })

            elif event_str in ("call:end", "call:ended", "call.end", "call.ended"):
                normalized = normalize_ws_event(event_str, payload)
                call_id_raw = normalized.payload.get("call_id") or payload.get("call_id") or payload.get("callId") or payload.get("id")
                if not call_id_raw:
                    continue
                try:
                    call_uuid = uuid.UUID(str(call_id_raw))
                    async with AsyncSessionLocal() as session:
                        user_obj = await session.get(User, user_id)
                        if not user_obj:
                            user_obj = User(id=user_id, name="Participant", email="", company_id=company_id)
                        service = ConnectService(session)
                        res = await service.update_call_status(
                            company_id=company_id,
                            user=user_obj,
                            call_id=call_uuid,
                            new_status="ended",
                        )
                        await websocket.send_json({
                            "type": "call:ended",
                            "event": "call:ended",
                            "call_id": str(call_uuid),
                            "callId": str(call_uuid),
                            "status": "ended",
                            "success": True,
                            "data": res,
                        })
                except Exception as e:
                    logger.warning("Failed to end call via WS: %s", e)
                    await websocket.send_json({
                        "type": "error",
                        "event": "error",
                        "code": getattr(e, "code", "CALL_END_FAILED"),
                        "message": getattr(e, "message", str(e)),
                        "call_id": str(call_id_raw),
                        "success": False,
                    })

            elif event_str in ("webrtc:signal", "call_signal", "signal", "call.signaling", "call.signal"):
                # Use canonical normalizer for WebRTC signals
                normalized = normalize_ws_event(event_str, payload)
                sig_type = get_canonical_signal_type(normalized.payload.get("signal_type"))
                if not sig_type:
                    # Fallback to legacy detection
                    sig_type = get_canonical_signal_type(payload.get("signal_type") or payload.get("signalType"))
                    if not sig_type:
                        raw_type = payload.get("type")
                        if raw_type and str(raw_type) not in ("webrtc:signal", "call_signal", "signal", "call.signaling", "call.signal"):
                            sig_type = get_canonical_signal_type(raw_type)
                        if not sig_type and isinstance(payload.get("signal"), dict):
                            sig_type = get_canonical_signal_type(payload["signal"].get("type"))
                        if not sig_type and isinstance(payload.get("payload"), dict):
                            sig_type = get_canonical_signal_type(payload["payload"].get("type"))
                        if not sig_type:
                            if "candidate" in payload:
                                sig_type = "ice_candidate"
                            elif isinstance(payload.get("sdp"), dict) and payload["sdp"].get("type"):
                                sig_type = get_canonical_signal_type(payload["sdp"].get("type"))

                call_id_raw = normalized.payload.get("call_id") or payload.get("call_id") or payload.get("callId") or payload.get("id")
                if not call_id_raw:
                    continue
                try:
                    call_uuid = uuid.UUID(str(call_id_raw))
                    
                    signal_content = normalized.payload.get("signal_content") or payload.get("payload") or payload.get("signal") or payload
                    target_user_raw = normalized.payload.get("target_user_id") or payload.get("targetUserId") or payload.get("target_user_id") or payload.get("recipientId") or payload.get("recipient_id")
                    target_uuid = uuid.UUID(str(target_user_raw)) if target_user_raw else None

                    async with AsyncSessionLocal() as session:
                        user_obj = await session.get(User, user_id)
                        if not user_obj:
                            user_obj = User(id=user_id, name="Signaler", email="", company_id=company_id)
                        service = ConnectService(session)
                        await service.handle_call_signal(
                            company_id=company_id,
                            user=user_obj,
                            call_id=call_uuid,
                            signal_type=str(sig_type or "signal"),
                            payload=signal_content,
                            target_user_id=target_uuid,
                        )
                except Exception as e:
                    logger.warning("Failed to forward WebRTC signal via WS: %s", e)
                    await websocket.send_json({
                        "type": "error",
                        "event": "error",
                        "code": getattr(e, "code", "SIGNAL_RELAY_FAILED"),
                        "message": getattr(e, "message", str(e)),
                        "call_id": str(call_id_raw),
                        "success": False,
                    })

    except WebSocketDisconnect:
        await ws_manager.disconnect(websocket)
    except Exception as e:
        logger.warning("WebSocket error for user %s: %s", user_id, e)
        await ws_manager.disconnect(websocket)
