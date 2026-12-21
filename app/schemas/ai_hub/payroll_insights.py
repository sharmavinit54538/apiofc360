"""Schemas for AI Hub Payroll Insights module."""

from __future__ import annotations

from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field
from app.schemas.ai_payroll import Amount, PayrollDashboardResponse


class PayrollInsightsOverview(PayrollDashboardResponse):
    model_config = ConfigDict(populate_by_name=True)

    monthlyPayrollCost: Amount
    forecastPayrollCost: Amount | None = None
    overtimeCost: Amount
    totalAnomalies: int
    healthScore: Amount | None = None
    complianceScore: Amount | None = None
    activeEmployeesCount: int


class AnalyzePayrollRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    cycle: str = Field(pattern=r"^[1-9][0-9]{3}-(0[1-9]|1[0-2])$")
    department: Optional[str] = None
    thresholdPercentage: Amount = Field(default=5, ge=0)


class PayrollAnalysisResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    cycle: str = Field(pattern=r"^[1-9][0-9]{3}-(0[1-9]|1[0-2])$")
    department: Optional[str] = None
    totalPayrollCost: Amount
    variancePercentage: Amount | None = None
    flaggedComponentsCount: int
    costDrivers: list[str] = Field(default_factory=list)
    breakdown: dict[str, Amount] = Field(default_factory=dict)
    recommendations: list[str] = Field(default_factory=list)


class PayrollAnomalyItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    employeeId: str
    employeeName: str
    department: str
    anomalyType: str
    expectedAmount: Amount | None = None
    actualAmount: Amount | None = None
    variancePct: Amount | None = None
    severity: str
    explanation: str


class PayrollAnomaliesPage(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[PayrollAnomalyItem]
    total: int
    page: int
    limit: int
    pages: int


class TaxAuditRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    taxYear: int = Field(ge=1000, le=9998)
    quarter: Optional[str] = Field(None, pattern=r"^[Qq]?[1-4]$")
    jurisdiction: Optional[str] = None


class TaxAuditResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    taxYear: int = Field(ge=1000, le=9998)
    quarter: Optional[str] = Field(None, pattern=r"^[Qq]?[1-4]$")
    jurisdiction: Optional[str] = None
    complianceScore: Amount | None = None
    tdsReconciledPct: Amount | None = None
    totalTaxDeducted: Amount
    discrepanciesCount: int
    discrepancies: list[dict[str, Any]] = Field(default_factory=list)
    auditReadiness: str | None = None
    recommendations: list[str] = Field(default_factory=list)
