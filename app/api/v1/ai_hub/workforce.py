"""AI Hub — Workforce Insights & Workforce Planning.

Contains two routers:
- insights_router: /api/v1/ai-hub/workforce-insights/*
- planning_router: /api/v1/ai-hub/workforce-planning/*
"""

from __future__ import annotations

from typing import Annotated, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import (
    reject_super_admin_operational_access,
    require_recruitment_reader,
    require_recruitment_writer,
)
from app.db.database import get_db_session
from app.schemas.ai_hub.workforce import (
    AnalyzeWorkforceRequest,
    DepartmentForecastItem,
    ForecastWorkforceRequest,
    ForecastWorkforceResult,
    HeadcountPlanningRequest,
    HeadcountPlanningResult,
    WorkforceAnalysisResult,
    WorkforceInsightsOverview,
    WorkforcePlanningOverview,
)
from app.schemas.auth import APIResponse
from app.services.ai_hub.utils import resolve_department_id
from app.services.ai_workforce_service import AIWorkforceService

insights_router = APIRouter(
    prefix="/ai-hub/workforce-insights", tags=["AI Hub - Workforce Insights"]
)
planning_router = APIRouter(
    prefix="/ai-hub/workforce-planning", tags=["AI Hub - Workforce Planning"]
)


def _require_tenant_company_id(claims: dict) -> uuid.UUID:
    reject_super_admin_operational_access(claims)
    raw = claims.get("company_id") if isinstance(claims, dict) else None
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant company context is required for workforce planning.",
        )
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid company identifier in token claims.",
        ) from exc


async def get_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AIWorkforceService:
    return AIWorkforceService(session=session)


# =============================================================================
# Workforce Insights Endpoints
# =============================================================================

@insights_router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[WorkforceInsightsOverview],
    summary="Workforce Insights Overview",
)
async def get_insights_overview(
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    service: Annotated[AIWorkforceService, Depends(get_service)],
) -> APIResponse[WorkforceInsightsOverview]:
    """Retrieve organization workforce capacity utilization, health, and productivity metrics."""
    company_id = _require_tenant_company_id(claims)
    dash = await service.get_dashboard(company_id=company_id)
    cap = await service.get_capacity_demand(company_id=company_id)
    top_dept = cap.department_capacity[0].department if cap.department_capacity else "N/A"
    under_cap = sum(1 for d in cap.department_capacity if d.gap_analysis > 0)

    data = WorkforceInsightsOverview(
        totalEmployees=int(dash.total_employees),
        utilizationRate=float(dash.utilization_rate),
        productivityScore=float(dash.productivity_score),
        workforceHealthScore=float(dash.workforce_health_score),
        departmentsCount=int(dash.departments_count),
        topPerformingDepartment=top_dept,
        underCapacityCount=under_cap,
    )
    return APIResponse[WorkforceInsightsOverview](
        success=True,
        message="Workforce insights overview fetched successfully.",
        data=data,
        errors=None,
    )


@insights_router.post(
    "/analyze",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[WorkforceAnalysisResult],
    summary="Analyze Workforce Utilization & Capacity",
)
async def analyze_workforce(
    payload: AnalyzeWorkforceRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[AIWorkforceService, Depends(get_service)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[WorkforceAnalysisResult]:
    """Perform workforce capacity analysis across specified metrics and department."""
    company_id = _require_tenant_company_id(claims)
    dept_id = await resolve_department_id(session, company_id, payload.department)

    dash = await service.get_dashboard(company_id=company_id, department_id=dept_id)

    data = WorkforceAnalysisResult(
        department=payload.department,
        timeframe=payload.timeframe,
        capacityUtilizationPct=float(dash.utilization_rate),
        productivityIndex=float(dash.productivity_score),
        burnoutRiskFactor=0.0,
        keyMetrics={
            "totalHeadcount": dash.total_employees,
            "workforceHealth": dash.workforce_health_score,
            "openPositions": dash.open_positions,
        },
        optimizationOpportunities=[],
        recommendations=[],
    )
    return APIResponse[WorkforceAnalysisResult](
        success=True,
        message="Workforce analysis completed successfully.",
        data=data,
        errors=None,
    )


# =============================================================================
# Workforce Planning Endpoints
# =============================================================================

@planning_router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[WorkforcePlanningOverview],
    summary="Workforce Planning Overview",
)
async def get_planning_overview(
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    service: Annotated[AIWorkforceService, Depends(get_service)],
) -> APIResponse[WorkforcePlanningOverview]:
    """Retrieve headcount demand and department breakdown from persisted company records."""
    company_id = _require_tenant_company_id(claims)
    dash = await service.get_dashboard(company_id=company_id)
    cap = await service.get_capacity_demand(company_id=company_id)

    current_hc = int(dash.total_employees)
    open_req_hc = sum(d.gap_analysis for d in cap.department_capacity)
    proj_hc = current_hc + open_req_hc

    dept_rows = [
        {
            "department": d.department,
            "current": d.current_capacity,
            "planned": d.projected_demand,
            "growth": f"+{round((d.gap_analysis / max(1, d.current_capacity)) * 100)}%" if d.gap_analysis > 0 else "0%",
        }
        for d in cap.department_capacity
    ]

    data = WorkforcePlanningOverview(
        currentHeadcount=current_hc,
        projectedHeadcount=proj_hc,
        requiredHiringCount=open_req_hc,
        estimatedHiringBudget=float(dash.hiring_budget),
        confidenceScore=100.0 if dept_rows else 0.0,
        departmentBreakdown=dept_rows,
    )
    return APIResponse[WorkforcePlanningOverview](
        success=True,
        message="Workforce planning overview fetched successfully.",
        data=data,
        errors=None,
    )


@planning_router.post(
    "/forecast",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ForecastWorkforceResult],
    summary="Forecast Workforce Headcount Demand",
)
async def forecast_workforce(
    payload: ForecastWorkforceRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[AIWorkforceService, Depends(get_service)],
) -> APIResponse[ForecastWorkforceResult]:
    """Forecast staffing demands from actual company department headcounts."""
    company_id = _require_tenant_company_id(claims)
    cap = await service.get_capacity_demand(company_id=company_id)
    cap_by_dept = {d.department.lower(): d for d in cap.department_capacity}

    if payload.departments:
        target_depts = [d for d in payload.departments if d.strip()]
    else:
        target_depts = [d.department for d in cap.department_capacity]

    dept_forecasts: list[DepartmentForecastItem] = []
    tot_cur = 0
    tot_fc = 0
    tot_cost = 0.0

    for dept_name in target_depts:
        existing = cap_by_dept.get(dept_name.strip().lower())
        cur = existing.current_capacity if existing else 0
        grow = int(round(cur * payload.growthRate))
        fc = cur + grow
        cost = 0.0

        tot_cur += cur
        tot_fc += fc
        tot_cost += cost

        dept_forecasts.append(
            DepartmentForecastItem(
                department=dept_name,
                currentHeadcount=cur,
                forecastHeadcount=fc,
                netNewHiresNeeded=grow,
                estimatedCost=cost,
            )
        )

    data = ForecastWorkforceResult(
        horizonMonths=payload.horizonMonths,
        overallGrowthRate=payload.growthRate,
        totalCurrentHeadcount=tot_cur,
        totalForecastHeadcount=tot_fc,
        totalNewHiresNeeded=tot_fc - tot_cur,
        totalEstimatedBudget=tot_cost,
        departmentForecasts=dept_forecasts,
    )
    return APIResponse[ForecastWorkforceResult](
        success=True,
        message=f"Workforce forecast completed for {payload.horizonMonths}-month horizon.",
        data=data,
        errors=None,
    )


@planning_router.post(
    "/headcount",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[HeadcountPlanningResult],
    summary="Optimize Headcount and Budget Allocation",
)
async def plan_headcount(
    payload: HeadcountPlanningRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[AIWorkforceService, Depends(get_service)],
) -> APIResponse[HeadcountPlanningResult]:
    """Simulate headcount allocation across real organization departments constrained by budget caps."""
    company_id = _require_tenant_company_id(claims)
    dash = await service.get_dashboard(company_id=company_id)
    cap = await service.get_capacity_demand(company_id=company_id)

    target_hires = int(round(dash.total_employees * payload.growthTarget))
    proj_spend = float(payload.budgetCap or 0.0) if target_hires > 0 else 0.0

    status_str = "OPTIMAL"
    if payload.budgetCap is not None:
        status_str = "WITHIN_BUDGET" if proj_spend <= payload.budgetCap else "EXCEEDED"

    total_cap = sum(d.current_capacity for d in cap.department_capacity)
    allocations = []
    for d in cap.department_capacity:
        share_pct = round((d.current_capacity / max(1, total_cap)) * 100.0, 1) if total_cap > 0 else 0.0
        allocations.append({
            "department": d.department,
            "allocatedHires": int(round(target_hires * (share_pct / 100.0))),
            "share": f"{share_pct}%",
        })

    data = HeadcountPlanningResult(
        growthTarget=payload.growthTarget,
        budgetCap=payload.budgetCap,
        allocatedHeadcount=target_hires,
        projectedSpend=proj_spend,
        budgetStatus=status_str,
        allocationsByDepartment=allocations,
        hiringPhases=[
            {"phase": "Phase 1 (Month 1-3)", "hires": int(round(target_hires * 0.40))},
            {"phase": "Phase 2 (Month 4-6)", "hires": int(round(target_hires * 0.35))},
            {"phase": "Phase 3 (Month 7-12)", "hires": max(0, target_hires - int(round(target_hires * 0.40)) - int(round(target_hires * 0.35)))},
        ],
    )
    return APIResponse[HeadcountPlanningResult](
        success=True,
        message="Headcount planning simulation completed successfully.",
        data=data,
        errors=None,
    )
