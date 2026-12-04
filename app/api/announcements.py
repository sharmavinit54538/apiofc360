"""Hardened Announcements API router with granular RBAC, pagination, lifecycle, attachments, and analytics."""

from __future__ import annotations

from datetime import date
import urllib.parse
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, File, Query, UploadFile, status
from fastapi.responses import FileResponse

from app.core.announcement_rbac import (
    AnnouncementActor,
    get_announcement_actor,
    require_announcement_permission,
)
from app.schemas.auth import APIResponse
from app.schemas.communication import (
    AnnouncementAcknowledgeRequest,
    AnnouncementAttachmentResponse,
    AnnouncementAuditLogResponse,
    AnnouncementCategoryCreate,
    AnnouncementCategoryResponse,
    AnnouncementCategoryUpdate,
    AnnouncementCreate,
    AnnouncementEngagementResponse,
    AnnouncementPinRequest,
    AnnouncementResponse,
    AnnouncementScheduleRequest,
    AnnouncementStatsResponse,
    AnnouncementUpdate,
    AudiencePreviewRequest,
    AudiencePreviewResponse,
    CommunicationDashboardView,
    PaginatedAnnouncementsResponse,
)
from app.services.communication_service import CommunicationService, get_communication_service

router = APIRouter(prefix="/announcements", tags=["Announcements"])


@router.get(
    "/permissions",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict[str, Any]],
    summary="Resolve caller announcement permissions",
)
async def get_my_announcement_permissions(
    actor: Annotated[AnnouncementActor, Depends(get_announcement_actor)],
) -> APIResponse[dict[str, Any]]:
    return APIResponse[dict[str, Any]](
        success=True,
        message="Announcement permissions retrieved.",
        data={
            "permissions": sorted(actor.permissions),
            "is_org_admin": actor.is_org_admin,
            "team_scoped": actor.team_scoped,
            "raw_role": actor.raw_role,
            "operational_role": actor.operational_role,
            "employee_id": str(actor.employee_id) if actor.employee_id else None,
            "department": actor.department,
            "branch": actor.branch,
        },
        errors=None,
    )


@router.get(
    "/stats",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementStatsResponse],
    summary="Get real-time announcement statistics",
)
async def get_announcement_stats(
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.read"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
    manage_mode: bool = Query(False),
) -> APIResponse[AnnouncementStatsResponse]:
    res = await service.get_stats(actor, manage_mode=manage_mode)
    return APIResponse[AnnouncementStatsResponse](
        success=True,
        message="Announcement statistics retrieved successfully.",
        data=res,
        errors=None,
    )


@router.get(
    "/unread-count",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict[str, int]],
    summary="Get unread announcements count for caller",
)
async def get_unread_announcements_count(
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.read"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[dict[str, int]]:
    stats = await service.get_stats(actor, manage_mode=False)
    return APIResponse[dict[str, int]](
        success=True,
        message="Unread announcement count retrieved.",
        data={
            "unread_count": stats.unread_count,
            "pending_acknowledgments_count": stats.pending_acknowledgments_count,
        },
        errors=None,
    )


@router.post(
    "/read-all",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict[str, int]],
    summary="Mark all authorized announcements as read",
)
async def mark_all_announcements_read(
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.read"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[dict[str, int]]:
    res = await service.mark_all_announcements_read(actor)
    return APIResponse[dict[str, int]](
        success=True,
        message="All announcements marked as read.",
        data=res,
        errors=None,
    )


@router.post(
    "/preview-audience",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AudiencePreviewResponse],
    summary="Preview eligible recipient count for audience targeting",
)
async def preview_announcement_audience(
    payload: AudiencePreviewRequest,
    actor: Annotated[AnnouncementActor, Depends(get_announcement_actor)],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AudiencePreviewResponse]:
    res = await service.preview_audience(actor, payload)
    return APIResponse[AudiencePreviewResponse](
        success=True,
        message="Audience preview calculated.",
        data=res,
        errors=None,
    )


@router.get(
    "/dashboard",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CommunicationDashboardView],
    summary="Get dashboard announcements feed for authorized tenant user",
)
async def get_announcements_dashboard(
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.read"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[CommunicationDashboardView]:
    res = await service.get_dashboard(
        actor.user_id,
        actor.company_id,
        actor.raw_role,
        actor=actor,
    )
    return APIResponse[CommunicationDashboardView](
        success=True,
        message="Dashboard announcements retrieved.",
        data=res,
        errors=None,
    )


@router.get(
    "/categories",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[AnnouncementCategoryResponse]],
    summary="List tenant announcement categories",
)
async def list_announcement_categories(
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.read"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
    include_inactive: bool = Query(False),
) -> APIResponse[list[AnnouncementCategoryResponse]]:
    res = await service.list_categories(actor, include_inactive=include_inactive)
    return APIResponse[list[AnnouncementCategoryResponse]](
        success=True,
        message="Announcement categories retrieved.",
        data=res,
        errors=None,
    )


@router.post(
    "/categories",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[AnnouncementCategoryResponse],
    summary="Create custom announcement category",
)
async def create_announcement_category(
    payload: AnnouncementCategoryCreate,
    actor: Annotated[
        AnnouncementActor,
        Depends(require_announcement_permission("announcements.categories.manage")),
    ],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementCategoryResponse]:
    res = await service.create_category(actor, payload)
    return APIResponse[AnnouncementCategoryResponse](
        success=True,
        message="Announcement category created.",
        data=res,
        errors=None,
    )


@router.put(
    "/categories/{category_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementCategoryResponse],
    summary="Update announcement category",
)
@router.patch(
    "/categories/{category_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementCategoryResponse],
    summary="Partially update announcement category",
)
async def update_announcement_category(
    category_id: uuid.UUID,
    payload: AnnouncementCategoryUpdate,
    actor: Annotated[
        AnnouncementActor,
        Depends(require_announcement_permission("announcements.categories.manage")),
    ],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementCategoryResponse]:
    res = await service.update_category(actor, category_id, payload)
    return APIResponse[AnnouncementCategoryResponse](
        success=True,
        message="Announcement category updated.",
        data=res,
        errors=None,
    )


@router.delete(
    "/categories/{category_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Delete or deactivate custom announcement category",
)
async def delete_announcement_category(
    category_id: uuid.UUID,
    actor: Annotated[
        AnnouncementActor,
        Depends(require_announcement_permission("announcements.categories.manage")),
    ],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[None]:
    await service.delete_category(actor, category_id)
    return APIResponse[None](
        success=True,
        message="Announcement category removed.",
        data=None,
        errors=None,
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[AnnouncementResponse],
    summary="Create announcement",
)
async def create_announcement(
    payload: AnnouncementCreate,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.create"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementResponse]:
    res = await service.create_announcement(actor, payload)
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement created successfully.",
        data=res,
        errors=None,
    )


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PaginatedAnnouncementsResponse],
    summary="List announcements with server-side filtering, search, sorting, and pagination",
)
async def list_announcements(
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.read"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
    manage_mode: bool = Query(False),
    active: bool = Query(True),
    status_filter: str | None = Query(None, alias="status"),
    include_archived: bool = Query(False),
    category: str | None = Query(None),
    priority: str | None = Query(None),
    department: str | None = Query(None),
    branch: str | None = Query(None),
    creator_id: uuid.UUID | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    is_pinned: bool | None = Query(None),
    search: str | None = Query(None),
    is_read: bool | None = Query(None),
    read_status: str | None = Query(None),
    pending_acknowledgment: bool | None = Query(None),
    sort_by: str | None = Query(None),
    sort_order: str | None = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    page_size: int | None = Query(None, ge=1, le=100),
) -> APIResponse[PaginatedAnnouncementsResponse]:
    resolved_read = is_read
    if resolved_read is None and read_status:
        rs = read_status.strip().lower()
        if rs == "read":
            resolved_read = True
        elif rs == "unread":
            resolved_read = False

    effective_limit = page_size or limit
    res = await service.list_announcements(
        actor,
        manage_mode=manage_mode,
        active=active,
        status_filter=status_filter,
        include_archived=include_archived,
        category=category,
        priority=priority,
        department=department,
        branch=branch,
        creator_id=creator_id,
        date_from=date_from,
        date_to=date_to,
        is_pinned=is_pinned,
        search=search,
        is_read=resolved_read,
        pending_acknowledgment=pending_acknowledgment,
        sort_by=sort_by,
        sort_order=sort_order,
        page=page,
        limit=effective_limit,
    )
    return APIResponse[PaginatedAnnouncementsResponse](
        success=True,
        message="Announcements fetched successfully.",
        data=res,
        errors=None,
    )


@router.get(
    "/{ann_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Get announcement details",
)
async def get_announcement_detail(
    ann_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.read"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
    mark_read: bool = Query(False),
) -> APIResponse[AnnouncementResponse]:
    res = await service.get_announcement(actor, ann_id, mark_read=mark_read)
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement details retrieved.",
        data=res,
        errors=None,
    )


@router.put(
    "/{ann_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Update announcement",
)
@router.patch(
    "/{ann_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Partially update announcement preserving omitted schedule fields",
)
async def update_announcement(
    ann_id: uuid.UUID,
    payload: AnnouncementUpdate,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.update"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementResponse]:
    res = await service.update_announcement(actor, ann_id, payload)
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement updated successfully.",
        data=res,
        errors=None,
    )


@router.delete(
    "/{ann_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Soft delete announcement",
)
async def delete_announcement(
    ann_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.delete"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[None]:
    await service.delete_announcement(actor, ann_id)
    return APIResponse[None](
        success=True,
        message="Announcement deleted successfully.",
        data=None,
        errors=None,
    )


@router.patch(
    "/{ann_id}/publish",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Publish announcement",
)
@router.post(
    "/{ann_id}/publish",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Publish announcement",
)
async def publish_announcement(
    ann_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.publish"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementResponse]:
    res = await service.publish_announcement(actor, ann_id)
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement published and active.",
        data=res,
        errors=None,
    )


@router.patch(
    "/{ann_id}/schedule",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Schedule announcement publication",
)
@router.post(
    "/{ann_id}/schedule",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Schedule announcement publication",
)
async def schedule_announcement(
    ann_id: uuid.UUID,
    payload: AnnouncementScheduleRequest,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.schedule"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementResponse]:
    res = await service.schedule_announcement(actor, ann_id, payload)
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement scheduled successfully.",
        data=res,
        errors=None,
    )


@router.patch(
    "/{ann_id}/cancel-schedule",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Cancel scheduled announcement back to draft",
)
@router.post(
    "/{ann_id}/cancel-schedule",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Cancel scheduled announcement back to draft",
)
async def cancel_announcement_schedule(
    ann_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.schedule"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementResponse]:
    res = await service.cancel_schedule(actor, ann_id)
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement schedule cancelled.",
        data=res,
        errors=None,
    )


@router.patch(
    "/{ann_id}/unpublish",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Unpublish announcement back to draft",
)
@router.post(
    "/{ann_id}/unpublish",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Unpublish announcement back to draft",
)
async def unpublish_announcement(
    ann_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.publish"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementResponse]:
    res = await service.unpublish_announcement(actor, ann_id)
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement unpublished and moved to drafts.",
        data=res,
        errors=None,
    )


@router.patch(
    "/{ann_id}/archive",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Archive announcement",
)
@router.post(
    "/{ann_id}/archive",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Archive announcement",
)
async def archive_announcement(
    ann_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.archive"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementResponse]:
    res = await service.archive_announcement(actor, ann_id)
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement archived.",
        data=res,
        errors=None,
    )


@router.patch(
    "/{ann_id}/restore",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Restore archived/expired announcement into drafts",
)
@router.post(
    "/{ann_id}/restore",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Restore archived/expired announcement into drafts",
)
async def restore_announcement(
    ann_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.restore"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementResponse]:
    res = await service.restore_announcement(actor, ann_id)
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement restored to drafts.",
        data=res,
        errors=None,
    )


@router.patch(
    "/{ann_id}/pin",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Pin or toggle pin state on announcement",
)
@router.post(
    "/{ann_id}/pin",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Pin or toggle pin state on announcement",
)
async def pin_announcement(
    ann_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.pin"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
    payload: AnnouncementPinRequest | None = Body(default=None),
) -> APIResponse[AnnouncementResponse]:
    desired = True if payload is None else payload.is_pinned
    res = await service.set_pin_status(actor, ann_id, desired)
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement pinned." if desired else "Announcement unpinned.",
        data=res,
        errors=None,
    )


@router.patch(
    "/{ann_id}/unpin",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Unpin announcement",
)
@router.post(
    "/{ann_id}/unpin",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Unpin announcement",
)
async def unpin_announcement(
    ann_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.pin"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementResponse]:
    res = await service.set_pin_status(actor, ann_id, False)
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement unpinned.",
        data=res,
        errors=None,
    )


@router.patch(
    "/{ann_id}/read",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Mark announcement as read",
)
@router.post(
    "/{ann_id}/read",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Mark announcement as read",
)
async def mark_announcement_as_read(
    ann_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.read"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementResponse]:
    res = await service.mark_announcement_read(actor, ann_id)
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement marked as read.",
        data=res,
        errors=None,
    )


@router.patch(
    "/{ann_id}/unread",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Mark announcement as unread",
)
@router.post(
    "/{ann_id}/unread",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Mark announcement as unread",
)
async def mark_announcement_as_unread(
    ann_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.read"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementResponse]:
    res = await service.mark_announcement_unread(actor, ann_id)
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement marked as unread.",
        data=res,
        errors=None,
    )


@router.post(
    "/{ann_id}/acknowledge",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementResponse],
    summary="Submit explicit employee acknowledgment for announcement",
)
async def acknowledge_announcement(
    ann_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.acknowledge"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
    payload: AnnouncementAcknowledgeRequest | None = Body(default=None),
) -> APIResponse[AnnouncementResponse]:
    res = await service.acknowledge_announcement(
        actor, ann_id, payload or AnnouncementAcknowledgeRequest()
    )
    return APIResponse[AnnouncementResponse](
        success=True,
        message="Announcement acknowledged successfully.",
        data=res,
        errors=None,
    )


@router.post(
    "/{ann_id}/attachments",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[AnnouncementAttachmentResponse],
    summary="Upload private attachment to announcement",
)
async def upload_announcement_attachment(
    ann_id: uuid.UUID,
    file: Annotated[UploadFile, File(...)],
    actor: Annotated[AnnouncementActor, Depends(get_announcement_actor)],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementAttachmentResponse]:
    res = await service.upload_attachment(actor, ann_id, file)
    return APIResponse[AnnouncementAttachmentResponse](
        success=True,
        message="Attachment uploaded successfully.",
        data=res,
        errors=None,
    )


@router.get(
    "/{ann_id}/attachments/{attachment_id}/download",
    status_code=status.HTTP_200_OK,
    summary="Authenticated download/preview for private announcement attachment",
)
async def download_announcement_attachment(
    ann_id: uuid.UUID,
    attachment_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(require_announcement_permission("announcements.read"))],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
    inline: bool = Query(False),
) -> FileResponse:
    file_path, original_name, mime_type = await service.get_attachment_for_download(
        actor, ann_id, attachment_id
    )
    allow_inline = inline and (
        mime_type.startswith("image/") or mime_type == "application/pdf"
    )
    disposition_type = "inline" if allow_inline else "attachment"
    quoted = urllib.parse.quote(original_name)
    return FileResponse(
        path=str(file_path),
        media_type=mime_type,
        headers={
            "Content-Disposition": f"{disposition_type}; filename=\"{original_name}\"; filename*=UTF-8''{quoted}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.delete(
    "/{ann_id}/attachments/{attachment_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Delete announcement attachment",
)
async def delete_announcement_attachment(
    ann_id: uuid.UUID,
    attachment_id: uuid.UUID,
    actor: Annotated[AnnouncementActor, Depends(get_announcement_actor)],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[None]:
    await service.delete_attachment(actor, ann_id, attachment_id)
    return APIResponse[None](
        success=True,
        message="Attachment deleted successfully.",
        data=None,
        errors=None,
    )


@router.get(
    "/{ann_id}/engagement",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnnouncementEngagementResponse],
    summary="Get announcement read & acknowledgment engagement report",
)
async def get_announcement_engagement_report(
    ann_id: uuid.UUID,
    actor: Annotated[
        AnnouncementActor,
        Depends(require_announcement_permission("announcements.analytics.read")),
    ],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[AnnouncementEngagementResponse]:
    res = await service.get_engagement_report(actor, ann_id)
    return APIResponse[AnnouncementEngagementResponse](
        success=True,
        message="Announcement engagement report retrieved.",
        data=res,
        errors=None,
    )


@router.get(
    "/{ann_id}/audit-logs",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[AnnouncementAuditLogResponse]],
    summary="Get immutable audit logs for announcement",
)
async def get_announcement_audit_logs(
    ann_id: uuid.UUID,
    actor: Annotated[
        AnnouncementActor,
        Depends(require_announcement_permission("announcements.analytics.read")),
    ],
    service: Annotated[CommunicationService, Depends(get_communication_service)],
) -> APIResponse[list[AnnouncementAuditLogResponse]]:
    res = await service.get_audit_logs(actor, ann_id)
    return APIResponse[list[AnnouncementAuditLogResponse]](
        success=True,
        message="Announcement audit logs retrieved.",
        data=res,
        errors=None,
    )
