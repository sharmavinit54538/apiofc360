"""FastAPI router for AI Analytics Center endpoints (/api/v1/ai/analytics/*)."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.schemas.analytics_center import (
    AnalyticsDashboardData,
    AnalyticsGeneratePayload,
    AnalyticsKPIsResponse,
    AnalyticsPredictPayload,
    AttritionPredictionResponse,
    ComplianceAnalyticsResponse,
    ExecutiveSummaryResponse,
    HeadcountForecastResponse,
    HealthAnalyticsResponse,
    HiringDemandResponse,
    PayrollTrendResponse,
    PerformanceAnalyticsResponse,
    RecruitmentAnalyticsResponse,
    SkillGapResponse,
    WorkforceAnalyticsResponse,
)
from app.schemas.auth import APIResponse
from app.services.analytics_access import (
    PAYROLL_ANALYTICS_ROLES,
    AnalyticsContext,
    assert_can_view_payroll_cost,
    require_analytics_access,
)
from app.services.analytics_center_service import AnalyticsCenterService

router = APIRouter(prefix="/ai/analytics", tags=["AI Analytics Center"])


async def get_analytics_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AnalyticsCenterService:
    return AnalyticsCenterService(session=session)


@router.get(
    "/dashboard",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnalyticsDashboardData],
    summary="Get Complete AI Insights Dashboard Data",
)
async def get_analytics_dashboard(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[AnalyticsDashboardData]:
    """Retrieve full AI Insights Dashboard dataset scoped strictly to the authenticated company and role."""
    data = await service.get_dashboard(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
        include_payroll=(ctx.role in PAYROLL_ANALYTICS_ROLES),
    )
    return APIResponse[AnalyticsDashboardData](
        success=True,
        message="AI Analytics dashboard fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/kpis",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnalyticsKPIsResponse],
    summary="Get Executive Analytics KPIs",
)
async def get_analytics_kpis(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[AnalyticsKPIsResponse]:
    """Retrieve executive KPIs derived from real company data."""
    data = await service.get_kpis(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
        include_payroll=(ctx.role in PAYROLL_ANALYTICS_ROLES),
    )
    return APIResponse[AnalyticsKPIsResponse](
        success=True,
        message="Analytics KPIs fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/headcount-forecast",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[HeadcountForecastResponse],
    summary="Get Headcount Forecast",
)
async def get_headcount_forecast(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
    forecast_months: int = Query(6, ge=1, le=24),
) -> APIResponse[HeadcountForecastResponse]:
    """Retrieve predictive headcount growth forecasts based on real hiring and exit velocity."""
    data = await service.get_headcount_forecast(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        forecast_months=forecast_months,
    )
    return APIResponse[HeadcountForecastResponse](
        success=True,
        message="Headcount forecast fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/hiring-demand",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[HiringDemandResponse],
    summary="Get Department Hiring Demand",
)
async def get_hiring_demand(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[HiringDemandResponse]:
    """Retrieve department-wise hiring demand, velocity, and cost estimates."""
    data = await service.get_hiring_demand(
        company_id=ctx.company_id,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
    )
    return APIResponse[HiringDemandResponse](
        success=True,
        message="Hiring demand fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/payroll-trend",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PayrollTrendResponse],
    summary="Get Payroll Trends & Forecast",
)
async def get_payroll_trend(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[PayrollTrendResponse]:
    """Retrieve monthly payroll trends, overtime costs, forecast costs, and budget variance."""
    assert_can_view_payroll_cost(ctx)
    data = await service.get_payroll_trend(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
    )
    return APIResponse[PayrollTrendResponse](
        success=True,
        message="Payroll trend fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/skill-gap",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[SkillGapResponse],
    summary="Get Skill Gap Analysis",
)
async def get_skill_gap(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
) -> APIResponse[SkillGapResponse]:
    """Retrieve organizational skill gaps and training course recommendations."""
    data = await service.get_skill_gap(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    return APIResponse[SkillGapResponse](
        success=True,
        message="Skill gap analysis fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/recruitment",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[RecruitmentAnalyticsResponse],
    summary="Get Recruitment Intelligence",
)
async def get_recruitment_analytics(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[RecruitmentAnalyticsResponse]:
    """Retrieve recruitment pipeline health, offer acceptance rates, and candidate quality scores."""
    data = await service.get_recruitment(
        company_id=ctx.company_id,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
    )
    return APIResponse[RecruitmentAnalyticsResponse](
        success=True,
        message="Recruitment analytics fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/performance",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PerformanceAnalyticsResponse],
    summary="Get Performance Intelligence",
)
async def get_performance_analytics(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[PerformanceAnalyticsResponse]:
    """Retrieve performance metrics, top/low performers count, and promotion readiness %."""
    data = await service.get_performance(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
    )
    return APIResponse[PerformanceAnalyticsResponse](
        success=True,
        message="Performance analytics fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/workforce",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[WorkforceAnalyticsResponse],
    summary="Get Workforce Intelligence",
)
async def get_workforce_analytics(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[WorkforceAnalyticsResponse]:
    """Retrieve workforce utilization rate, productivity score, and health score."""
    data = await service.get_workforce(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
    )
    return APIResponse[WorkforceAnalyticsResponse](
        success=True,
        message="Workforce analytics fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/health",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[HealthAnalyticsResponse],
    summary="Get Employee Health Analytics",
)
async def get_health_analytics(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[HealthAnalyticsResponse]:
    """Retrieve burnout risks, wellbeing score, and workload analysis."""
    data = await service.get_health(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
    )
    return APIResponse[HealthAnalyticsResponse](
        success=True,
        message="Employee health analytics fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/compliance",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ComplianceAnalyticsResponse],
    summary="Get Compliance Analytics",
)
async def get_compliance_analytics(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[ComplianceAnalyticsResponse]:
    """Retrieve compliance score, open risks, missing docs, and audit readiness %."""
    data = await service.get_compliance(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
    )
    return APIResponse[ComplianceAnalyticsResponse](
        success=True,
        message="Compliance analytics fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/attrition",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AttritionPredictionResponse],
    summary="Get Attrition Prediction Metrics",
)
async def get_attrition_prediction(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[AttritionPredictionResponse]:
    """Retrieve high risk employees list, flight risk scores, and department attrition trends."""
    data = await service.get_attrition(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
    )
    return APIResponse[AttritionPredictionResponse](
        success=True,
        message="Attrition prediction metrics fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/summary",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExecutiveSummaryResponse],
    summary="Get AI Executive Summary",
)
async def get_executive_summary(
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    date_range: Optional[str] = Query(None),
) -> APIResponse[ExecutiveSummaryResponse]:
    """Retrieve data-driven executive summary, key insights, risks, and recommendations."""
    data = await service.get_summary(
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        start_date=start_date,
        end_date=end_date,
        date_range=date_range,
        include_payroll=(ctx.role in PAYROLL_ANALYTICS_ROLES),
    )
    return APIResponse[ExecutiveSummaryResponse](
        success=True,
        message="Executive summary fetched successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/generate",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AnalyticsDashboardData],
    summary="Trigger Analytics Computation",
)
async def generate_analytics(
    payload: AnalyticsGeneratePayload,
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
) -> APIResponse[AnalyticsDashboardData]:
    """Trigger manual computation of AI analytics snapshot."""
    data = await service.generate_analytics(
        payload=payload,
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
        include_payroll=(ctx.role in PAYROLL_ANALYTICS_ROLES),
    )
    return APIResponse[AnalyticsDashboardData](
        success=True,
        message="Analytics computation completed successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/predict",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[HeadcountForecastResponse],
    summary="Run Predictive Model Simulation",
)
async def predict_analytics(
    payload: AnalyticsPredictPayload,
    ctx: Annotated[AnalyticsContext, Depends(require_analytics_access)],
    service: Annotated[AnalyticsCenterService, Depends(get_analytics_service)],
) -> APIResponse[HeadcountForecastResponse]:
    """Run AI predictive headcount simulation."""
    data = await service.predict_analytics(
        payload=payload,
        company_id=ctx.company_id,
        allowed_employee_ids=ctx.allowed_employee_ids,
    )
    return APIResponse[HeadcountForecastResponse](
        success=True,
        message="Predictive simulation completed successfully.",
        data=data,
        errors=None,
    )
