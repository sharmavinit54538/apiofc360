"""AI Hub — Payroll Insights (/api/v1/ai-hub/payroll-insights/*)."""

from __future__ import annotations

from typing import Annotated, Optional
from datetime import date

from fastapi import APIRouter, Depends, Query, status


from app.api.v1.ai_payroll import get_ai_payroll_service, get_payroll_dashboard, requested_period
from app.schemas.ai_hub.payroll_insights import (
    AnalyzePayrollRequest,
    PayrollAnomaliesPage,
    PayrollAnomalyItem,
    PayrollAnalysisResult,
    PayrollInsightsOverview,
    TaxAuditRequest,
    TaxAuditResult,
)
from app.schemas.auth import APIResponse
from app.services.ai_payroll_service import AIPayrollService

router = APIRouter(prefix="/ai-hub/payroll-insights", tags=["AI Hub - Payroll Insights"])


router.add_api_route("/dashboard", get_payroll_dashboard, methods=["GET"])


@router.get("")
async def get_overview(
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
    period: Annotated[date | None, Depends(requested_period)],
    refresh: bool = False,
) -> APIResponse[PayrollInsightsOverview]:
    result = await service.get_dashboard(period, refresh)
    dash = result.data
    data = PayrollInsightsOverview(
        **dash.model_dump(), monthlyPayrollCost=dash.monthly_payroll,
        forecastPayrollCost=dash.forecast_next_month, overtimeCost=dash.overtime_cost,
        totalAnomalies=dash.total_anomalies, healthScore=dash.payroll_health_score,
        complianceScore=dash.compliance_score, activeEmployeesCount=dash.active_employees,
    )
    return APIResponse[PayrollInsightsOverview](
        success=True, message="Payroll insights overview fetched successfully.",
        data=data, meta=result.meta.model_dump(mode="json"),
    )


@router.post("/analyze")
async def analyze_payroll(
    payload: AnalyzePayrollRequest,
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[PayrollAnalysisResult]:
    return APIResponse[PayrollAnalysisResult](
        success=True, message="Payroll analysis completed successfully.",
        data=await service.analyze(payload),
    )


@router.get(
    "/anomalies",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[PayrollAnomaliesPage],
    summary="List Payroll Anomalies (Paginated)",
)
async def list_anomalies(
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: Optional[str] = Query(None),
    sort_by: Optional[str] = Query(None, alias="sortBy"),
    sort_order: Optional[str] = Query(None, alias="sortOrder"),
) -> APIResponse[PayrollAnomaliesPage]:
    """Retrieve paginated list of payroll calculation anomalies and variance flags."""
    res = await service.get_anomalies()

    items: list[PayrollAnomalyItem] = [
        PayrollAnomalyItem(
            id=str(a.id),
            employeeId=str(a.employee_id),
            employeeName=a.employee_name,
            department=a.department,
            anomalyType=a.issue, severity=a.severity, explanation=a.recommendation,
        )
        for a in res.anomalies
    ]

    if search:
        s_lower = search.lower()
        items = [
            it for it in items
            if s_lower in it.employeeName.lower()
            or s_lower in it.department.lower()
            or s_lower in it.anomalyType.lower()
            or s_lower in it.explanation.lower()
        ]

    if sort_by in {"employeeName", "department", "severity", "anomalyType", "id"}:
        reverse = (sort_order or "").lower() == "desc"
        items.sort(key=lambda x: getattr(x, sort_by), reverse=reverse)

    total = len(items)
    offset = (page - 1) * limit
    paged = items[offset : offset + limit]
    pages = (total + limit - 1) // limit if limit > 0 else 0

    data = PayrollAnomaliesPage(
        items=paged,
        total=total,
        page=page,
        limit=limit,
        pages=pages,
    )
    return APIResponse[PayrollAnomaliesPage](
        success=True,
        message="Payroll anomalies fetched successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/tax-audit",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[TaxAuditResult],
    summary="Execute Statutory Tax Audit",
)
async def audit_taxes(
    payload: TaxAuditRequest,
    service: Annotated[AIPayrollService, Depends(get_ai_payroll_service)],
) -> APIResponse[TaxAuditResult]:
    """Review paid INR payslip TDS for the Indian financial year beginning in taxYear."""
    return APIResponse[TaxAuditResult](
        success=True, message="Payslip TDS review completed.",
        data=await service.audit_taxes(payload),
    )
