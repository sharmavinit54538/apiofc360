"""FastAPI routers for AI Leave Assistant endpoints (/api/v1/ai/leave-assistant and /api/v1/ai/leave/*)."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.schemas.ai_leave import (
    AnalyzeLeaveRequestPayload,
    ApprovalSuggestionItem,
    DetectConflictsPayload,
    ForecastLeaveRequestPayload,
    GenerateSuggestionsPayload,
    LeaveAnalyticsResponse,
    LeaveApprovalSuggestionsResponse,
    LeaveAssistantChatRequest,
    LeaveAssistantChatResponse,
    LeaveAssistantDashboardResponse,
    LeaveChatHistoryResponse,
    LeaveConflictsResponse,
    LeaveDashboardResponse,
    LeaveDistributionResponse,
    LeaveEligibilityRequest,
    LeaveEligibilityResponse,
    LeaveForecastResponse,
    LeaveRequestDetailResponse,
    LeaveTrendsResponse,
    TeamAvailabilityResponse,
)
from app.schemas.auth import APIResponse
from app.services.ai_leave_service import AILeaveService
from app.services.leave_assistant_access import (
    LeaveAssistantContext,
    require_leave_assistant_access,
    require_leave_manager_or_admin,
)

router = APIRouter(prefix="/ai/leave", tags=["AI Leave Assistant"])
assistant_router = APIRouter(prefix="/ai/leave-assistant", tags=["AI Leave Assistant"])


async def get_ai_leave_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AILeaveService:
    return AILeaveService(session=session)


# ── Canonical Unified Endpoint (/api/v1/ai/leave-assistant) ───────────────────


@assistant_router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveAssistantDashboardResponse],
    summary="Get Unified AI Leave Assistant Workspace",
)
async def get_leave_assistant_workspace(
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
    department_id: Optional[uuid.UUID] = Query(None),
) -> APIResponse[LeaveAssistantDashboardResponse]:
    """Return role-scoped Leave Assistant KPIs, balances, policies, holidays, team availability, conflicts, and history."""
    data = await service.get_unified_dashboard(ctx, department_id=department_id)
    return APIResponse[LeaveAssistantDashboardResponse](
        success=True,
        message="Leave Assistant dashboard fetched successfully.",
        data=data,
        errors=None,
    )


@assistant_router.post(
    "/eligibility",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveEligibilityResponse],
    summary="Verify Leave Eligibility Against Policies and Holidays",
)
async def check_leave_eligibility(
    payload: LeaveEligibilityRequest,
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
) -> APIResponse[LeaveEligibilityResponse]:
    """Validate leave dates against balances, company settings, holidays, weekly offs, overlaps, and manager leave."""
    data = await service.check_leave_eligibility(ctx, payload)
    return APIResponse[LeaveEligibilityResponse](
        success=True,
        message="Leave eligibility verified.",
        data=data,
        errors=None,
    )


@assistant_router.post(
    "/chat",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveAssistantChatResponse],
    summary="Ask AI Leave Assistant (Policy & Balance Q&A)",
)
async def ask_leave_assistant(
    payload: LeaveAssistantChatRequest,
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
) -> APIResponse[LeaveAssistantChatResponse]:
    """Answer leave policy and balance questions grounded strictly in PostgreSQL company records."""
    data = await service.ask_leave_assistant(ctx, payload.query)
    return APIResponse[LeaveAssistantChatResponse](
        success=True,
        message="Leave Assistant response generated successfully.",
        data=data,
        errors=None,
    )


@assistant_router.get(
    "/history",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveChatHistoryResponse],
    summary="Get AI Leave Assistant Conversation History",
)
async def get_leave_assistant_history(
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
) -> APIResponse[LeaveChatHistoryResponse]:
    """Retrieve persisted Leave Assistant interactions for the current user and tenant."""
    data = await service.get_chat_history(ctx, page=page, limit=limit)
    return APIResponse[LeaveChatHistoryResponse](
        success=True,
        message="Leave Assistant conversation history fetched successfully.",
        data=data,
        errors=None,
    )


# ── Granular Leave Intelligence Endpoints (/api/v1/ai/leave/*) ────────────────


@router.get(
    "/dashboard",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveDashboardResponse],
    summary="Get AI Leave Assistant Dashboard KPIs",
)
async def get_leave_dashboard(
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
    department_id: Optional[uuid.UUID] = Query(None),
) -> APIResponse[LeaveDashboardResponse]:
    """Retrieve role-scoped leave KPIs from real PostgreSQL records."""
    data = await service.get_dashboard(
        company_id=ctx.company_id,
        department_id=department_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    return APIResponse[LeaveDashboardResponse](
        success=True,
        message="Leave dashboard fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/forecast",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveForecastResponse],
    summary="Get Leave Forecast",
)
async def get_leave_forecast(
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
    group_by: str = Query("weekly", description="daily | weekly | monthly"),
    department_id: Optional[uuid.UUID] = Query(None),
    weeks_ahead: int = Query(12, ge=1, le=52),
    days_ahead: Optional[int] = Query(None, ge=1, le=90),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
) -> APIResponse[LeaveForecastResponse]:
    """Retrieve expected leave demand forecast over upcoming weeks based on scheduled leaves and history."""
    data = await service.get_forecast(
        company_id=ctx.company_id,
        group_by=group_by,
        department_id=department_id,
        weeks_ahead=weeks_ahead,
        days_ahead=days_ahead,
        start_date=start_date,
        end_date=end_date,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    return APIResponse[LeaveForecastResponse](
        success=True,
        message="Leave forecast fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/distribution",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveDistributionResponse],
    summary="Get Leave Type Distribution",
)
async def get_leave_distribution(
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
    department_id: Optional[uuid.UUID] = Query(None),
) -> APIResponse[LeaveDistributionResponse]:
    """Retrieve real leave type distribution scoped to caller authorization."""
    data = await service.get_distribution(
        company_id=ctx.company_id,
        department_id=department_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    return APIResponse[LeaveDistributionResponse](
        success=True,
        message="Leave distribution fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/approval-suggestions",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveApprovalSuggestionsResponse],
    summary="Get AI Leave Approval Suggestions",
)
async def get_approval_suggestions(
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
    department_id: Optional[uuid.UUID] = Query(None),
) -> APIResponse[LeaveApprovalSuggestionsResponse]:
    """Retrieve leave approval recommendations for Manager/HR Admin pending queues."""
    require_leave_manager_or_admin(ctx)
    data = await service.get_approval_suggestions(
        company_id=ctx.company_id,
        department_id=department_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    return APIResponse[LeaveApprovalSuggestionsResponse](
        success=True,
        message="Pending leave review facts retrieved.",
        data=data,
        errors=None,
    )


@router.get(
    "/conflicts",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveConflictsResponse],
    summary="Get Leave Conflict Detections",
)
async def get_leave_conflicts(
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
    department_id: Optional[uuid.UUID] = Query(None),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
) -> APIResponse[LeaveConflictsResponse]:
    """Detect real team overlap, manager absence, and holiday leave conflicts."""
    require_leave_manager_or_admin(ctx)
    data = await service.get_conflicts(
        company_id=ctx.company_id,
        department_id=department_id,
        start_date=start_date,
        end_date=end_date,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    return APIResponse[LeaveConflictsResponse](
        success=True,
        message="Leave conflicts fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/team-availability",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[TeamAvailabilityResponse],
    summary="Get Team Availability Analysis",
)
async def get_team_availability(
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
    department_id: Optional[uuid.UUID] = Query(None),
    target_date: Optional[date] = Query(None),
) -> APIResponse[TeamAvailabilityResponse]:
    """Retrieve real team, department, and shift availability metrics."""
    require_leave_manager_or_admin(ctx)
    data = await service.get_team_availability(
        company_id=ctx.company_id,
        department_id=department_id,
        target_date=target_date,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    return APIResponse[TeamAvailabilityResponse](
        success=True,
        message="Team availability fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/trends",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveTrendsResponse],
    summary="Get Leave Trends",
)
async def get_leave_trends(
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
    department_id: Optional[uuid.UUID] = Query(None),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    employee_id: Optional[uuid.UUID] = Query(None),
    leave_type: Optional[str] = Query(None),
    leave_status: str = Query("APPROVED"),
    group_by: str = Query("monthly"),
    location: Optional[str] = Query(None),
    reporting_manager_id: Optional[uuid.UUID] = Query(None),
) -> APIResponse[LeaveTrendsResponse]:
    """Retrieve historical leave volume trends across months from PostgreSQL."""
    data = await service.get_trends(
        company_id=ctx.company_id,
        department_id=department_id,
        start_date=start_date,
        end_date=end_date,
        employee_id=employee_id,
        leave_type=leave_type,
        leave_status=leave_status,
        group_by=group_by,
        location=location,
        reporting_manager_id=reporting_manager_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    return APIResponse[LeaveTrendsResponse](
        success=True,
        message="Leave trends fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/analytics",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveAnalyticsResponse],
    summary="Get Leave Analytics Overview",
)
async def get_leave_analytics(
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
    department_id: Optional[uuid.UUID] = Query(None),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    employee_id: Optional[uuid.UUID] = Query(None),
    leave_type: Optional[str] = Query(None),
    leave_status: str = Query("APPROVED"),
    location: Optional[str] = Query(None),
    reporting_manager_id: Optional[uuid.UUID] = Query(None),
) -> APIResponse[LeaveAnalyticsResponse]:
    """Retrieve real leave performance analytics, availability rate, and peak months."""
    data = await service.get_analytics(
        company_id=ctx.company_id,
        department_id=department_id,
        start_date=start_date,
        end_date=end_date,
        employee_id=employee_id,
        leave_type=leave_type,
        leave_status=leave_status,
        location=location,
        reporting_manager_id=reporting_manager_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    return APIResponse[LeaveAnalyticsResponse](
        success=True,
        message="Leave analytics fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/request/{leave_request_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveRequestDetailResponse],
    summary="Get Leave Request Details",
)
async def get_leave_request_detail(
    leave_request_id: uuid.UUID,
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
) -> APIResponse[LeaveRequestDetailResponse]:
    """Retrieve detailed information for a specific Leave Request within caller tenant & RBAC scope."""
    data = await service.get_leave_request_detail(leave_request_id=leave_request_id, ctx=ctx)
    return APIResponse[LeaveRequestDetailResponse](
        success=True,
        message="Leave request details fetched successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/analyze",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ApprovalSuggestionItem],
    summary="Analyze Leave Request via AI",
)
async def analyze_leave_request(
    payload: AnalyzeLeaveRequestPayload,
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
) -> APIResponse[ApprovalSuggestionItem]:
    """Trigger real AI LLM evaluation of a pending leave request (requires Manager/HR Admin scope)."""
    require_leave_manager_or_admin(ctx)
    data = await service.analyze_leave_request(leave_request_id=payload.leave_request_id, ctx=ctx)
    return APIResponse[ApprovalSuggestionItem](
        success=True,
        message=("AI analysis unavailable; human review required."
                 if data.recommendation == "ANALYSIS_UNAVAILABLE"
                 else "Leave request analysis completed successfully."),
        data=data,
        errors=None,
    )


@router.post(
    "/forecast",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveForecastResponse],
    summary="Generate AI Leave Demand Forecast",
)
async def forecast_leave_demand(
    payload: ForecastLeaveRequestPayload,
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
) -> APIResponse[LeaveForecastResponse]:
    """Run leave demand forecast from real schedule and history records."""
    data = await service.get_forecast(
        company_id=ctx.company_id,
        department_id=payload.department_id,
        weeks_ahead=payload.weeks_ahead,
        days_ahead=payload.days_ahead,
        start_date=payload.start_date,
        end_date=payload.end_date,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    return APIResponse[LeaveForecastResponse](
        success=True,
        message="Leave demand forecast generated successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/generate-suggestions",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveApprovalSuggestionsResponse],
    summary="Generate AI Approval Suggestions",
)
async def generate_approval_suggestions(
    payload: GenerateSuggestionsPayload,
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
) -> APIResponse[LeaveApprovalSuggestionsResponse]:
    """Generate rule-grounded approval suggestions for pending leave requests."""
    require_leave_manager_or_admin(ctx)
    data = await service.get_approval_suggestions(
        company_id=ctx.company_id,
        department_id=payload.department_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    return APIResponse[LeaveApprovalSuggestionsResponse](
        success=True,
        message="Pending leave review facts retrieved.",
        data=data,
        errors=None,
    )


@router.post(
    "/detect-conflicts",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveConflictsResponse],
    summary="Detect Leave Conflicts via AI",
)
async def detect_leave_conflicts(
    payload: DetectConflictsPayload,
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_ai_leave_service)],
) -> APIResponse[LeaveConflictsResponse]:
    """Detect real leave overlaps, manager unavailability, and holiday conflicts."""
    require_leave_manager_or_admin(ctx)
    data = await service.get_conflicts(
        company_id=ctx.company_id,
        department_id=payload.department_id,
        start_date=payload.start_date,
        end_date=payload.end_date,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    return APIResponse[LeaveConflictsResponse](
        success=True,
        message="Leave conflicts detected successfully.",
        data=data,
        errors=None,
    )
