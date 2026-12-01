"""AI Hub — Analytics Center (/api/v1/ai-hub/analytics-center/*)."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.schemas.ai_hub.analytics_center import (
    AnalyzeAnalyticsRequest,
    AnalyzeAnalyticsResult,
    AnalyticsCenterOverview,
    AttritionAnalysisResponse,
    AttritionDepartmentItem,
    AttritionRiskProfile,
    DiversityAnalysisResponse,
    DiversityBreakdownItem,
    ExecutiveSummaryResponse,
)
from app.schemas.auth import APIResponse
from app.services.ai_hub.utils import resolve_department_id
from app.services.analytics_access import (
    PAYROLL_ANALYTICS_ROLES,
    AnalyticsContext,
    require_analytics_access,
)
from app.services.analytics_center_service import AnalyticsCenterService

router = APIRouter(prefix="/ai-hub/analytics-center", tags=["AI Hub - Analytics Center"])


async def get_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AnalyticsCenterService:
    return AnalyticsCenterService(session=session)


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnalyticsCenterOverview],
    summary="Analytics Center Overview",
)
async def get_overview(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[AnalyticsCenterOverview]:
    """Retrieve multi-module organization analytics dashboard KPIs."""
    dash = await service.get_dashboard(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
        include_payroll=(ctx.role in PAYROLL_ANALYTICS_ROLES),
    )

    kpi_dict = {item.get("key"): item.get("value") for item in dash.kpis}
    offer_rate = dash.recruitment.get("offerAcceptanceRate")

    data = AnalyticsCenterOverview(
        totalAiInsights=dash.summary.totalInsights,
        workforceHealthScore=kpi_dict.get("workforce_health"),
        attritionRiskPct=kpi_dict.get("attrition_risk"),
        hiringEfficiencyPct=float(offer_rate) if offer_rate is not None else None,
        payrollHealthPct=kpi_dict.get("payroll_health"),
        complianceScore=kpi_dict.get("compliance_score"),
        activeEmployees=int(kpi_dict.get("active_employees") or 0),
        openPositions=int(kpi_dict.get("open_positions") or 0),
        hasData=dash.has_data,
        kpis=dash.kpis,
    )
    return APIResponse[AnalyticsCenterOverview](
        success=True,
        message="Analytics center overview retrieved successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/attrition",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AttritionAnalysisResponse],
    summary="Attrition & Flight Risk Analytics",
)
async def get_attrition(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[AttritionAnalysisResponse]:
    """Fetch predictive attrition risks and department breakdown."""
    res = await service.get_attrition(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
    )

    dept_items = [
        AttritionDepartmentItem(
            department=item.get("department", "General"),
            attritionPct=item.get("attrition_pct"),
            headcount=int(item.get("headcount", 0)),
            exitsCount=int(item.get("exits_count", 0)),
            riskLevel=str(item.get("risk_level", "LOW")),
        )
        for item in res.department_attrition
    ]

    top_profiles = [
        AttritionRiskProfile(
            employeeId=str(item.employee_id),
            employeeName=item.employee_name,
            department=item.department,
            riskScore=float(item.flight_risk_score),
            riskFactors=item.risk_factors,
        )
        for item in res.items[:5]
    ]

    recommendations: list[str] = []
    if res.high_risk_count > 0:
        recommendations.append(
            f"Conduct retention reviews for {res.high_risk_count} employee(s) flagged at high flight risk."
        )
    high_depts = [d.department for d in dept_items if d.riskLevel == "HIGH"]
    if high_depts:
        recommendations.append(
            f"Audit exit drivers and workload in high-attrition department(s): {', '.join(high_depts)}."
        )

    data = AttritionAnalysisResponse(
        highRiskCount=res.high_risk_count,
        flightRiskScore=res.flight_risk_score,
        departmentAttrition=dept_items,
        topRiskProfiles=top_profiles,
        mitigationRecommendations=recommendations,
    )
    return APIResponse[AttritionAnalysisResponse](
        success=True,
        message="Attrition analytics fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/diversity",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[DiversityAnalysisResponse],
    summary="Workforce Diversity Analytics",
)
async def get_diversity(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_service)],
) -> APIResponse[DiversityAnalysisResponse]:
    """Compute demographic and department distribution metrics without exposing or decrypting PII."""
    div = await service.repo.get_diversity_statistics(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )

    gender_items = [DiversityBreakdownItem(**item) for item in div["gender_breakdown"]]
    dept_items = [DiversityBreakdownItem(**item) for item in div["department_breakdown"]]

    insights: list[str] = []
    if div["total_employees"] > 0:
        insights.append(
            f"Analyzed {div['total_employees']} active employee(s) across {len(dept_items)} department(s)."
        )
        if div["diversity_score"] is not None:
            insights.append(f"Gender diversity balance index is {div['diversity_score']:.1f}%.")
        if div["leadership_diversity_pct"] is not None:
            insights.append(f"Non-male representation in leadership roles is {div['leadership_diversity_pct']:.1f}%.")

    data = DiversityAnalysisResponse(
        totalEmployees=div["total_employees"],
        genderDiversity=gender_items,
        departmentDiversity=dept_items,
        leadershipDiversityPct=div["leadership_diversity_pct"],
        diversityScore=div["diversity_score"],
        insights=insights,
    )
    return APIResponse[DiversityAnalysisResponse](
        success=True,
        message="Diversity analytics fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/executive-summary",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExecutiveSummaryResponse],
    summary="Executive Summary",
)
async def get_executive_summary(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[ExecutiveSummaryResponse]:
    """Retrieve high-level narrative workforce summary and priorities."""
    summary_data = await service.get_summary(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
        include_payroll=(ctx.role in PAYROLL_ANALYTICS_ROLES),
    )

    data = ExecutiveSummaryResponse(
        totalInsights=summary_data.total_insights,
        executiveSummary=summary_data.executive_summary,
        keyInsights=summary_data.key_insights,
        risks=summary_data.risks,
        opportunities=summary_data.opportunities,
        recommendations=summary_data.recommended_actions,
    )
    return APIResponse[ExecutiveSummaryResponse](
        success=True,
        message="Executive summary generated successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/analyze",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnalyzeAnalyticsResult],
    summary="Execute Targeted Analytics Analysis",
)
async def analyze_analytics(
    payload: AnalyzeAnalyticsRequest,
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_service)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[AnalyzeAnalyticsResult]:
    """Perform category-specific analytics query filtered by department or timeframe."""
    department_id = await resolve_department_id(session, ctx.company_id, payload.filters.department)
    dash = await service.get_dashboard(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        department_id=department_id,
        date_range=payload.timeframe,
        include_payroll=(ctx.role in PAYROLL_ANALYTICS_ROLES),
    )

    dept_target = payload.filters.department or "Organization-wide"
    kpi_map = {item["key"]: item["value"] for item in dash.kpis}

    result = AnalyzeAnalyticsResult(
        category=payload.category,
        timeframe=payload.timeframe,
        filtersApplied={"department": payload.filters.department, "location": payload.filters.location},
        summary=dash.summary.executive_summary or f"No analytics records found for {dept_target} in timeframe '{payload.timeframe}'.",
        metrics={
            "activeEmployees": kpi_map.get("active_employees", 0),
            "workforceHealth": kpi_map.get("workforce_health"),
            "attritionRiskPct": kpi_map.get("attrition_risk"),
            "complianceScore": kpi_map.get("compliance_score"),
            "totalInsights": dash.summary.totalInsights,
        },
        recommendations=dash.summary.recommendations,
    )
    return APIResponse[AnalyzeAnalyticsResult](
        success=True,
        message="Analytics analysis executed successfully.",
        data=result,
        errors=None,
    )
