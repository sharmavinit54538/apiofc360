"""AI Hub — Leave Assistant (/api/v1/ai-hub/leave-assistant/*)."""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.schemas.ai_hub.leave_assistant import (
    AnalyzeLeaveRequest,
    ForecastLeaveRequest,
    LeaveAnalysisResult,
    LeaveAssistantOverview,
    LeaveForecastDataPoint,
    LeaveForecastResult,
)
from app.schemas.auth import APIResponse
from app.services.ai_hub.utils import resolve_department_id
from app.services.ai_leave_service import AILeaveService
from app.services.leave_assistant_access import (
    LeaveAssistantContext,
    require_leave_assistant_access,
    require_leave_manager_or_admin,
)

router = APIRouter(prefix="/ai-hub/leave-assistant", tags=["AI Hub - Leave Assistant"])


async def get_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AILeaveService:
    return AILeaveService(session=session)


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveAssistantOverview],
    summary="Leave Assistant Overview",
)
async def get_overview(
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_service)],
) -> APIResponse[LeaveAssistantOverview]:
    """Retrieve overall leave management KPIs, approvals, and team availability scoped strictly to caller."""
    dash = await service.get_dashboard(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    analytics = await service.get_analytics(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    total_leaves = dash.approved_requests + dash.rejected_requests + dash.pending_leave_requests
    conflicts_cnt = int(dash.leave_conflicts_count) if ctx.can_view_team else 0

    peak_risk = "NO_DATA"
    if total_leaves > 0 or dash.team_availability_percentage is not None:
        peak_risk = "HIGH" if conflicts_cnt >= 5 else ("MEDIUM" if conflicts_cnt >= 2 else "LOW")

    data = LeaveAssistantOverview(
        totalLeaves=total_leaves,
        pendingApprovals=int(dash.pending_leave_requests),
        conflictsDetected=conflicts_cnt,
        averageLeaveDays=analytics.avg_duration_days,
        teamAvailabilityPct=dash.team_availability_percentage if ctx.can_view_team else None,
        peakLeaveRisk=peak_risk,
        hasData=total_leaves > 0 or dash.team_availability_percentage is not None,
    )
    return APIResponse[LeaveAssistantOverview](
        success=True,
        message="Leave assistant overview fetched successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/analyze",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveAnalysisResult],
    summary="Analyze Department-wide Leave Patterns",
)
async def analyze_leave(
    payload: AnalyzeLeaveRequest,
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_service)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[LeaveAnalysisResult]:
    """Perform role-scoped department leave pattern analysis using real PostgreSQL records."""
    require_leave_manager_or_admin(ctx)
    dept_id = await resolve_department_id(session, ctx.company_id, payload.department)

    dash = await service.get_dashboard(
        company_id=ctx.company_id,
        department_id=dept_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    analytics = await service.get_analytics(
        company_id=ctx.company_id,
        department_id=dept_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )

    reviewed_total = dash.approved_requests + dash.rejected_requests
    approval_rate = (
        round((dash.approved_requests / reviewed_total) * 100.0, 1)
        if reviewed_total > 0
        else None
    )
    total_requests = dash.approved_requests + dash.rejected_requests + dash.pending_leave_requests

    recommendations: list[str] = []
    if dash.leave_conflicts_count > 0:
        recommendations.append(
            f"Review {dash.leave_conflicts_count} detected leave overlap(s) before approving pending requests."
        )
    if dash.pending_leave_requests > 0:
        recommendations.append(
            f"Resolve {dash.pending_leave_requests} pending leave request(s) to maintain roster visibility."
        )
    if analytics.peak_months:
        recommendations.append(
            f"Plan backup coverage around historically active leave month(s): {', '.join(analytics.peak_months[:2])}."
        )

    data = LeaveAnalysisResult(
        timeframe=payload.timeframe,
        department=payload.department,
        totalRequests=total_requests,
        approvalRate=approval_rate,
        avgDurationDays=analytics.avg_duration_days,
        peakMonths=analytics.peak_months,
        topLeaveTypes=[
            {"type": item["leave_type"], "count": item["count"], "days": item["days_taken"]}
            for item in analytics.type_distribution
        ],
        conflictsCount=int(dash.leave_conflicts_count),
        recommendations=recommendations,
    )
    return APIResponse[LeaveAnalysisResult](
        success=True,
        message="Leave analysis completed successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/forecast",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveForecastResult],
    summary="Forecast Upcoming Leave Demand",
)
async def forecast_leave(
    payload: ForecastLeaveRequest,
    ctx: Annotated[LeaveAssistantContext, Depends(require_leave_assistant_access)],
    service: Annotated[AILeaveService, Depends(get_service)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[LeaveForecastResult]:
    """Forecast expected leave volume and coverage impact between real dates."""
    require_leave_manager_or_admin(ctx)
    try:
        s_dt = date.fromisoformat(payload.startDate)
        e_dt = date.fromisoformat(payload.endDate)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="startDate and endDate must be valid YYYY-MM-DD dates.",
        ) from exc
    if s_dt > e_dt:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="startDate must be earlier than or equal to endDate.",
        )

    weeks_span = max(1, min(52, ((e_dt - s_dt).days + 6) // 7))
    dept_id = await resolve_department_id(session, ctx.company_id, payload.department)

    raw_forecast = await service.get_forecast(
        company_id=ctx.company_id,
        group_by="weekly",
        department_id=dept_id,
        weeks_ahead=weeks_span,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )

    forecast_points = [
        LeaveForecastDataPoint(
            periodLabel=item.period_label,
            expectedLeaveDays=float(item.expected_leave_days),
            riskLevel=item.peak_risk_level,
            affectedDepartment=item.affected_department,
        )
        for item in raw_forecast.data
    ]

    total_days = round(sum(p.expectedLeaveDays for p in forecast_points), 1)
    if not forecast_points:
        impact = "NO_DATA"
    elif total_days >= 40:
        impact = "HIGH"
    elif total_days >= 15:
        impact = "MODERATE"
    else:
        impact = "LOW"

    high_weeks = [p.periodLabel for p in forecast_points if p.riskLevel in ("HIGH", "MEDIUM")]
    recs: list[str] = []
    if high_weeks:
        recs.append(f"Prepare shift/sprint backup coverage during elevated demand periods: {', '.join(high_weeks[:3])}.")

    data = LeaveForecastResult(
        startDate=payload.startDate,
        endDate=payload.endDate,
        department=payload.department,
        totalExpectedDays=total_days,
        projectedImpactLevel=impact,
        forecast=forecast_points,
        coverageRecommendations=recs,
    )
    return APIResponse[LeaveForecastResult](
        success=True,
        message="Leave forecast generated successfully.",
        data=data,
        errors=None,
    )
