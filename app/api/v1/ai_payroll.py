"""FastAPI router for AI Payroll Insights endpoints (/api/v1/ai/payroll/*)."""

from __future__ import annotations

import uuid
from typing import Annotated
from datetime import date

from fastapi import APIRouter, Depends, Query, status, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.services.payroll_insights_access import require_payroll_insights_access
from app.schemas.auth import APIResponse
from app.schemas.ai_payroll import (
    AnalyzePayrollPayload,
    CostAnalysisResponse,
    CostByDepartmentResponse,
    DetectAnomaliesPayload,
    DetectFraudPayload,
    EmployeePayrollDetailResponse,
    FraudDetectionResponse,
    PayrollAnalyticsResponse,
    PayrollAnomaliesResponse,
    PayrollDashboardResponse,
    PayrollForecastPayload,
    PayrollForecastResponse,
    PayrollHealthScoreResponse,
    SalaryBenchmarkingResponse,
)
from app.services.ai_payroll_service import AIPayrollService

router = APIRouter(prefix="/ai/payroll", tags=["AI Payroll Insights"])


async def get_ai_payroll_service(
    company_id: Annotated[uuid.UUID, Depends(require_payroll_insights_access)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AIPayrollService:
    return AIPayrollService(session, company_id)


def requested_period(
    period: str | None = Query(None, pattern=r"^[1-9][0-9]{3}-(0[1-9]|1[0-2])$"),
    month: int | None = Query(None, ge=1, le=12),
    year: int | None = Query(None, ge=1000, le=9998),
) -> date | None:
    if period and (year or month) or bool(year) != bool(month):
        raise HTTPException(422, "Supply period or both year and month.")
    if period:
        if period.startswith("9999"):
            raise HTTPException(422, "Period is outside the forecast range.")
        return date.fromisoformat(period + "-01")
    return date(year, month, 1) if year else None


@router.get("/dashboard")
async def get_payroll_dashboard(
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
    period: Annotated[date | None, Depends(requested_period)],
    refresh: bool = False,
) -> APIResponse[PayrollDashboardResponse]:
    snapshot = await service.get_dashboard(period, refresh)
    return APIResponse[PayrollDashboardResponse](
        success=True, message="Payroll dashboard fetched successfully.",
        data=snapshot.data, meta=snapshot.meta.model_dump(mode="json"),
    )


@router.get(
    "/forecast",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PayrollForecastResponse],
    summary="Get Payroll Forecast",
)
async def get_payroll_forecast(
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
    months_ahead: int = Query(12, ge=1, le=12, description="Forecast horizon in months (1-12)"),
) -> APIResponse[PayrollForecastResponse]:
    """Retrieve predictive payroll cost forecast over next 1, 3, 6, or 12 months."""
    data = await service.get_forecast(months_ahead=months_ahead)
    return APIResponse[PayrollForecastResponse](
        success=True,
        message="Payroll forecast fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/cost-analysis",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CostAnalysisResponse],
    summary="Get Payroll Cost Analysis",
)
async def get_payroll_cost_analysis(
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[CostAnalysisResponse]:
    """Retrieve overall cost trends, salary distributions, cost drivers, and wage component breakdown."""
    data = await service.get_cost_analysis()
    return APIResponse[CostAnalysisResponse](
        success=True,
        message="Payroll cost analysis fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/cost-by-department",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CostByDepartmentResponse],
    summary="Get Cost By Department",
)
async def get_cost_by_department(
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[CostByDepartmentResponse]:
    """Retrieve payroll cost breakdown grouped by department (Total Cost, Avg Salary, Headcount, Overtime, Bonus)."""
    data = await service.get_cost_by_department()
    return APIResponse[CostByDepartmentResponse](
        success=True,
        message="Cost by department fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/benchmarking",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[SalaryBenchmarkingResponse],
    summary="Get Salary Benchmarking Analysis",
)
async def get_salary_benchmarking(
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[SalaryBenchmarkingResponse]:
    """Compare employee salaries against internal role averages."""
    data = await service.get_benchmarking()
    return APIResponse[SalaryBenchmarkingResponse](
        success=True,
        message="Salary benchmarking fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/anomalies",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PayrollAnomaliesResponse],
    summary="Get Payroll Anomaly Detections",
)
async def get_payroll_anomalies(
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[PayrollAnomaliesResponse]:
    """Detect unexpected salary spikes, excess overtime, missing deductions, and payroll variance."""
    data = await service.get_anomalies()
    return APIResponse[PayrollAnomaliesResponse](
        success=True,
        message="Payroll anomalies fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/fraud-detection",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[FraudDetectionResponse],
    summary="Get Payroll Fraud Flags",
)
async def get_payroll_fraud_detection(
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[FraudDetectionResponse]:
    """Identify duplicate PAN references among active employees."""
    data = await service.get_fraud_detection()
    return APIResponse[FraudDetectionResponse](
        success=True,
        message="Fraud detection flags fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/health-score",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PayrollHealthScoreResponse],
    summary="Get Payroll Health Index",
)
async def get_payroll_health_score(
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[PayrollHealthScoreResponse]:
    """Retrieve composite Payroll Health Score (0-100) based on workforce readiness, disbursements, filings and exceptions."""
    data = await service.get_health_score()
    return APIResponse[PayrollHealthScoreResponse](
        success=True,
        message="Payroll health score fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/analytics",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PayrollAnalyticsResponse],
    summary="Get Payroll Analytics Overview",
)
async def get_payroll_analytics(
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[PayrollAnalyticsResponse]:
    """Retrieve overall payroll analytics, monthly trends, and cost distribution percentages."""
    data = await service.get_analytics()
    return APIResponse[PayrollAnalyticsResponse](
        success=True,
        message="Payroll analytics fetched successfully.",
        data=data,
        errors=None,
    )


@router.get(
    "/employee/{employee_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[EmployeePayrollDetailResponse],
    summary="Get Employee Payroll Details",
)
async def get_employee_payroll_detail(
    employee_id: uuid.UUID,
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[EmployeePayrollDetailResponse]:
    """Retrieve specific employee payroll compensation breakdown, CTC, monthly gross/net pay, and payslips."""
    data = await service.get_employee_payroll_detail(employee_id=employee_id)
    return APIResponse[EmployeePayrollDetailResponse](
        success=True,
        message="Employee payroll detail fetched successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/forecast",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PayrollForecastResponse],
    summary="Generate AI Payroll Forecast",
)
async def forecast_payroll(
    payload: PayrollForecastPayload,
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[PayrollForecastResponse]:
    """Project assigned monthly CTC and approved recurring bonuses."""
    data = await service.get_forecast(months_ahead=payload.months_ahead, department_id=payload.department_id)
    return APIResponse[PayrollForecastResponse](
        success=True,
        message="Payroll forecast generated successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/analyze",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CostAnalysisResponse],
    summary="Analyze Payroll Run via AI",
)
async def analyze_payroll(
    payload: AnalyzePayrollPayload,
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[CostAnalysisResponse]:
    """Report cost for a specific payroll run."""
    data = await service.get_cost_analysis(run_id=payload.payroll_run_id)
    return APIResponse[CostAnalysisResponse](
        success=True,
        message="Payroll analysis completed successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/detect-anomalies",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PayrollAnomaliesResponse],
    summary="Detect Payroll Anomalies via AI",
)
async def detect_anomalies(
    payload: DetectAnomaliesPayload,
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[PayrollAnomaliesResponse]:
    """Run AI anomaly detection for unexpected salary variations or statutory discrepancies."""
    data = await service.get_anomalies(payload.department_id)
    return APIResponse[PayrollAnomaliesResponse](
        success=True,
        message="Payroll anomalies detected successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/detect-fraud",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[FraudDetectionResponse],
    summary="Detect Payroll Fraud via AI",
)
async def detect_fraud(
    payload: DetectFraudPayload,
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[FraudDetectionResponse]:
    """Run AI fraud detection scanner for ghost employees, duplicate accounts, and unauthorized pay adjustments."""
    data = await service.get_fraud_detection(payload.department_id)
    return APIResponse[FraudDetectionResponse](
        success=True,
        message="Payroll fraud detection completed successfully.",
        data=data,
        errors=None,
    )
