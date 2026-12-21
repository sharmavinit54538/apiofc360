"""Pydantic schemas for AI Payroll Insights module APIs."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any, Optional
from decimal import Decimal, ROUND_HALF_UP
from pydantic import PlainSerializer
from pydantic import BaseModel, ConfigDict, Field



def number(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


Amount = Annotated[Decimal, PlainSerializer(number, return_type=float, when_used="json")]


class ReadinessCheck(BaseModel):
    code: str
    count: int


class HealthFactor(BaseModel):
    code: str
    passed: int
    total: int


class Insight(BaseModel):
    code: str
    change: Amount | None = None
    department: str | None = None
    count: int | None = None
    due_date: date | None = None
    title: str | None = None


class PayrollDashboardResponse(BaseModel):
    monthly_payroll: Amount
    previous_month_payroll: Amount
    forecast_next_month: Amount | None
    payroll_growth_pct: Amount | None
    payroll_health_score: Amount | None
    total_employees_paid: int
    pending_payroll: Amount
    payroll_processing_status: str
    health_breakdown: list[HealthFactor]
    readiness_checks: list[ReadinessCheck]
    insights: list[Insight]
    active_employees: int
    overtime_cost: Amount
    total_anomalies: int
    compliance_score: Amount | None
    failed_payroll_count: int


class PayrollMeta(BaseModel):
    period: str
    previous_period: str | None
    currency: str
    basis: str = "NET_PAY"
    forecast_basis: str = "MONTHLY_CTC_PLUS_APPROVED_RECURRING_BONUSES"
    has_payroll_data: bool
    reason: str | None
    source_run_id: uuid.UUID | None
    source_run_ids: list[uuid.UUID]
    source_run_status: str | None
    fallback_to_latest_period: bool
    last_synced_at: datetime
    is_ai_narrative_enabled: bool = False


class PayrollSnapshot(BaseModel):
    data: PayrollDashboardResponse
    meta: PayrollMeta


class ForecastDataPoint(BaseModel):
    """Forecast data point for a month or quarter."""

    label: str
    actual_payroll: Amount | None = None
    forecast_payroll: Amount | None = None
    growth_pct: Amount | None = None
    confidence_score: Amount | None = None

    model_config = ConfigDict(from_attributes=True)


class PayrollForecastResponse(BaseModel):
    """Payroll Forecast series across next month, quarter, 6m, 12m."""

    period: str = "Next 12 Months"
    actual_payroll: Amount | None = None
    forecast_payroll: Amount | None = None
    growth_pct: Amount | None = None
    confidence_score: Amount | None = None
    data: list[ForecastDataPoint] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class DepartmentCostItem(BaseModel):
    """Department payroll cost breakdown."""

    department: str
    total_cost: Amount
    avg_salary: Amount
    headcount: int
    overtime_cost: Amount
    bonus_cost: Amount

    model_config = ConfigDict(from_attributes=True)


class CostByDepartmentResponse(BaseModel):
    """Cost by Department list."""

    total_payroll_cost: Amount
    department_costs: list[DepartmentCostItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class SalaryBenchmarkItem(BaseModel):
    """Salary Benchmarking record."""

    employee_id: uuid.UUID
    employee_name: str
    department: str
    role: str
    experience_years: Amount | None = None
    current_salary: Amount
    company_avg: Amount
    market_avg: Amount | None = None
    salary_gap: Amount
    recommendation: str

    model_config = ConfigDict(from_attributes=True)


class SalaryBenchmarkingResponse(BaseModel):
    """Salary Benchmarking analysis list."""

    total_employees_analyzed: int
    items: list[SalaryBenchmarkItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class AnomalyItem(BaseModel):
    """Payroll anomaly record."""

    employee_id: uuid.UUID
    employee_name: str
    department: str
    id: uuid.UUID
    issue: str
    severity: str
    confidence: Amount | None = None
    recommendation: str

    model_config = ConfigDict(from_attributes=True)


class PayrollAnomaliesResponse(BaseModel):
    """Payroll anomaly detection list."""

    total_anomalies: int
    anomalies: list[AnomalyItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class FraudFlagItem(BaseModel):
    """Fraud detection flag record."""

    fraud_type: str = Field(..., description="GHOST_EMPLOYEE | DUPLICATE_BANK_ACCOUNT | DUPLICATE_PAN | FAKE_OVERTIME | UNUSUAL_SALARY_INCREASE")
    risk_level: str
    employee_id: uuid.UUID
    employee_name: str
    department: str
    description: str
    recommendation: str

    model_config = ConfigDict(from_attributes=True)


class FraudDetectionResponse(BaseModel):
    """Payroll fraud detection analysis list."""

    total_fraud_flags: int
    fraud_flags: list[FraudFlagItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class PayrollHealthScoreResponse(BaseModel):
    """Payroll Health Score (0-100) and factors."""

    health_score: Amount | None
    accuracy_score: Amount | None = None
    processing_time_score: Amount | None = None
    error_rate: Amount | None = None
    failed_payroll_count: int = 0
    compliance_score: Amount | None = None
    tax_accuracy_score: Amount | None = None
    insights: list[str] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class CostPoint(BaseModel):
    month: str
    cost: Amount


class CostAnalysisResponse(BaseModel):
    """Cost Analysis summary."""

    total_payroll_cost: Amount
    cost_trend: list[CostPoint] = Field(default_factory=list)
    salary_distribution: list[dict[str, Any]] = Field(default_factory=list)
    cost_drivers: list[str] = Field(default_factory=list)
    payroll_breakdown: dict[str, Amount] = Field(default_factory=dict)

    model_config = ConfigDict(from_attributes=True)


class PayrollAnalyticsResponse(BaseModel):
    """Payroll Analytics overview."""

    monthly_trend: list[dict[str, Any]] = Field(default_factory=list)
    department_breakdown: list[dict[str, Any]] = Field(default_factory=list)
    cost_distribution: list[dict[str, Any]] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class EmployeePayrollDetailResponse(BaseModel):
    """Employee payroll details."""

    employee_id: uuid.UUID
    employee_name: str
    department: str
    designation: str
    ctc: Amount | None
    monthly_gross: Amount | None
    monthly_net: Amount | None
    bank_account_masked: Optional[str] = None
    pan_masked: Optional[str] = None
    payslip_count: int = 0

    model_config = ConfigDict(from_attributes=True)


# Request Payloads
class PayrollForecastPayload(BaseModel):
    """Payload to request payroll forecast."""

    months_ahead: int = Field(12, ge=1, le=12)
    department_id: Optional[uuid.UUID] = None


class AnalyzePayrollPayload(BaseModel):
    """Payload to analyze a payroll run."""

    payroll_run_id: Optional[uuid.UUID] = None


class DetectAnomaliesPayload(BaseModel):
    """Payload to detect payroll anomalies."""

    department_id: Optional[uuid.UUID] = None


class DetectFraudPayload(BaseModel):
    """Payload to detect payroll fraud."""

    department_id: Optional[uuid.UUID] = None
