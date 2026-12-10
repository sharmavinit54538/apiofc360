"""Smart Live Activity Feed API routes (REST + SSE)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
from typing import Annotated, AsyncGenerator, Optional
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import AsyncSessionLocal, get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.audit_log import AuditLog
from app.schemas.activity_feed import ActivityFeedItem, ActivityFeedListResponse
from app.schemas.auth import APIResponse
from app.services.activity_feed_service import (
    OPERATIONAL_ROLES,
    ActivityFeedService,
    can_role_view_activity,
    subscribe_company,
    unsubscribe_company,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/activity-feed", tags=["Smart Activity Feed"])


def _extract_tenant_caller(claims: dict) -> tuple[uuid.UUID, uuid.UUID, str]:
    role = str(claims.get("role") or "").strip().lower()
    if role not in OPERATIONAL_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Activity feed is restricted to authorized organization members.",
        )
    company_id_raw = claims.get("company_id")
    user_id_raw = claims.get("sub")
    if not company_id_raw or not user_id_raw:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant and user context required.",
        )
    return uuid.UUID(str(company_id_raw)), uuid.UUID(str(user_id_raw)), role


@router.get(
    "",
    response_model=APIResponse[ActivityFeedListResponse],
    summary="Get normalized, role-scoped organization activity feed",
)
async def get_activity_feed(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: Optional[str] = Query(None, max_length=120),
    module: Optional[str] = Query(None, max_length=50),
    event_type: Optional[str] = Query(None, max_length=100),
    actor_id: Optional[str] = Query(None, max_length=36),
    severity: Optional[str] = Query(None, max_length=20),
    date_from: Optional[datetime] = Query(None),
    date_to: Optional[datetime] = Query(None),
) -> APIResponse[ActivityFeedListResponse]:
    company_id, user_id, role = _extract_tenant_caller(claims)
    service = ActivityFeedService(session)
    data = await service.get_feed(
        company_id=company_id,
        caller_user_id=user_id,
        caller_role=role,
        page=page,
        limit=limit,
        search=search,
        module=module,
        event_type=event_type,
        actor_id=actor_id,
        severity=severity,
        date_from=date_from,
        date_to=date_to,
    )
    return APIResponse[ActivityFeedListResponse](
        success=True,
        message="Activity feed retrieved.",
        data=data,
        errors=None,
    )


@router.get(
    "/stream",
    summary="Real-time SSE stream for tenant-scoped activity feed events",
)
async def stream_activity_feed(
    request: Request,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    if (
        request.query_params.get("token")
        or request.query_params.get("jwt")
        or request.query_params.get("access_token")
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Authentication via query string is not permitted. Use the Authorization header.",
        )

    company_id, user_id, role = _extract_tenant_caller(claims)

    async def event_generator() -> AsyncGenerator[str, None]:
        queue = subscribe_company(company_id)
        try:
            async with AsyncSessionLocal() as session:
                service = ActivityFeedService(session)
                caller_emp_id, team_user_ids, team_emp_ids, _, company_name = (
                    await service._load_caller_context(company_id, user_id, role)
                )

                # Catch up on missed events using Last-Event-ID
                if last_event_id:
                    try:
                        last_uuid = uuid.UUID(last_event_id.strip())
                        ref_res = await session.execute(
                            select(AuditLog.created_at).where(
                                AuditLog.id == last_uuid,
                                AuditLog.company_id == company_id,
                            )
                        )
                        last_created_at = ref_res.scalar_one_or_none()
                        if last_created_at:
                            missed_stmt = (
                                select(AuditLog)
                                .where(
                                    AuditLog.company_id == company_id,
                                    ~AuditLog.action.ilike("SUPER_ADMIN_%"),
                                    or_(
                                        AuditLog.created_at > last_created_at,
                                        and_(
                                            AuditLog.created_at == last_created_at,
                                            AuditLog.id != last_uuid,
                                        ),
                                    ),
                                )
                                .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
                                .limit(50)
                            )
                            missed_logs = list((await session.execute(missed_stmt)).scalars().all())
                            missed_items = await service.normalize_logs(
                                missed_logs, company_id=company_id, company_name=company_name
                            )
                            for item in missed_items:
                                if can_role_view_activity(
                                    item,
                                    role=role,
                                    caller_user_id=user_id,
                                    caller_emp_id=caller_emp_id,
                                    team_user_ids=set(team_user_ids),
                                    team_emp_ids=set(team_emp_ids),
                                ):
                                    payload = json.dumps(item.model_dump(mode="json"))
                                    yield f"id: {item.id}\nevent: activity.created\ndata: {payload}\n\n"
                    except Exception as ex:
                        logger.debug("Failed processing Last-Event-ID %s: %s", last_event_id, ex)

            # Emit initial connected event
            yield f"event: connected\ndata: {json.dumps({'status': 'live', 'time': datetime.now(timezone.utc).isoformat()})}\n\n"

            while True:
                if await request.is_disconnected():
                    break
                try:
                    raw_payload = await asyncio.wait_for(queue.get(), timeout=20.0)
                    item = ActivityFeedItem.model_validate(raw_payload)
                    if can_role_view_activity(
                        item,
                        role=role,
                        caller_user_id=user_id,
                        caller_emp_id=caller_emp_id,
                        team_user_ids=set(team_user_ids),
                        team_emp_ids=set(team_emp_ids),
                    ):
                        yield f"id: {item.id}\nevent: activity.created\ndata: {json.dumps(raw_payload, default=str)}\n\n"
                except asyncio.TimeoutError:
                    yield f"event: ping\ndata: {json.dumps({'time': datetime.now(timezone.utc).isoformat()})}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            unsubscribe_company(company_id, queue)

    headers = {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }
    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=headers)
