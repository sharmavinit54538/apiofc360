"""Pydantic schemas for AI Analytics Center module APIs."""

from __future__ import annotations

import uuid
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field


class AnalyticsKPIItem(BaseModel):
    """Specific KPI metric item."""

    key: str = Field(..., description="Metric key")
    label: str = Field(..., description="Metric display name")
    value: Any = Field(None, description="Current value or null when unavailable")
    change: Optional[str] = Field(None, description="Trend change indicator vs previous period")
    trend: str = Field("NO_DATA", description="UP | DOWN | STABLE | NO_DATA")
    category: str = Field("Workforce", description="Category grouping")
    available: bool = Field(True, description="Whether backing data is available")

    model_config = ConfigDict(from_attributes=True)


class HeadcountForecastItem(BaseModel):
    """Headcount forecast monthly point."""

    period: str = Field(..., description="Month or Quarter")
    actual_headcount: Optional[int] = Field(None, description="Actual headcount")
    forecast_headcount: int = Field(0, description="Predicted headcount")
    hiring_impact: int = Field(0, description="Expected hires")
    attrition_impact: int = Field(0, description="Expected departures")

    model_config = ConfigDict(from_attributes=True)


class HiringDemandItem(BaseModel):
    """Department hiring demand item."""

    department: str = Field(..., description="Department name")
    open_positions: int = Field(0, description="Current vacancies")
    demand_level: str = Field("LOW", description="HIGH | MEDIUM | LOW")
    hiring_velocity: Optional[str] = Field(None, description="Avg days to hire if available")
    estimated_cost: Optional[str] = Field(None, description="Budget/salary estimate if available")

    model_config = ConfigDict(from_attributes=True)


class PayrollTrendItem(BaseModel):
    """Monthly payroll trend item."""

    month: str = Field(..., description="Month")
    payroll_cost: float = Field(0.0, description="Actual payroll cost")
    overtime_cost: float = Field(0.0, description="Actual overtime cost")
    forecast_cost: Optional[float] = Field(None, description="Projected cost based on trend")

    model_config = ConfigDict(from_attributes=True)


class SkillGapItem(BaseModel):
    """Skill gap analysis item."""

    skill_name: str = Field(..., description="Skill title")
    department: str = Field("General", description="Department")
    current_level: Optional[float] = Field(None, description="Current level 0-5")
    required_level: Optional[float] = Field(None, description="Required level 0-5")
    gap_index: Optional[float] = Field(None, description="Gap index")
    training_recommendation: Optional[str] = Field(None, description="Course recommendation if available")

    model_config = ConfigDict(from_attributes=True)


class AttritionRiskItem(BaseModel):
    """High flight risk employee item."""

    employee_id: uuid.UUID
    employee_name: str
    department: str
    flight_risk_score: float = Field(..., description="Risk score 0-100")
    risk_factors: list[str] = Field(default_factory=list, description="Key risk drivers")
    recommendation: Optional[str] = Field(None, description="Actionable retention recommendation")

    model_config = ConfigDict(from_attributes=True)


class ExecutiveSummaryData(BaseModel):
    """Executive summary payload for AI Analytics Center."""

    totalInsights: int = Field(0, description="Total AI insights generated")
    total_insights: int = Field(0, description="Total AI insights generated")
    executiveSummary: str = Field("", description="Executive summary markdown")
    executive_summary: str = Field("", description="Executive summary text")
    recommendations: list[str] = Field(default_factory=list, description="Top actionable recommendations")
    keyInsights: list[str] = Field(default_factory=list, description="Key insights list")
    risks: list[str] = Field(default_factory=list, description="Critical risks list")
    opportunities: list[str] = Field(default_factory=list, description="Growth opportunities")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class AnalyticsDashboardData(BaseModel):
    """Data payload structure for fetchAIInsightsDashboard thunk."""

    has_data: bool = Field(False, description="Whether organization has analytics data")
    hasData: bool = Field(False, description="CamelCase alias for has_data")
    kpis: list[dict[str, Any]] = Field(default_factory=list)
    summary: ExecutiveSummaryData = Field(default_factory=ExecutiveSummaryData)
    headcountForecast: list[HeadcountForecastItem] = Field(default_factory=list)
    headcount_forecast: list[HeadcountForecastItem] = Field(default_factory=list)
    hiringDemand: list[HiringDemandItem] = Field(default_factory=list)
    hiring_demand: list[HiringDemandItem] = Field(default_factory=list)
    payrollTrend: list[PayrollTrendItem] = Field(default_factory=list)
    payroll_trend: list[PayrollTrendItem] = Field(default_factory=list)
    skillGap: list[SkillGapItem] = Field(default_factory=list)
    skill_gap: list[SkillGapItem] = Field(default_factory=list)
    recruitment: dict[str, Any] = Field(default_factory=dict)
    performance: dict[str, Any] = Field(default_factory=dict)
    employeeHealth: dict[str, Any] = Field(default_factory=dict)
    employee_health: dict[str, Any] = Field(default_factory=dict)
    compliance: dict[str, Any] = Field(default_factory=dict)
    attrition: dict[str, Any] = Field(default_factory=dict)
    charts: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class AnalyticsKPIsResponse(BaseModel):
    """KPI metrics summary."""

    total_ai_insights: int = 0
    predictive_models_count: int = 0
    workforce_health_score: Optional[float] = None
    attrition_risk_pct: Optional[float] = None
    hiring_efficiency_pct: Optional[float] = None
    employee_satisfaction_score: Optional[float] = None
    payroll_health_pct: Optional[float] = None
    compliance_score: Optional[float] = None
    productivity_index: Optional[float] = None
    organization_efficiency: Optional[float] = None
    open_positions: int = 0
    active_employees: int = 0
    kpis: list[AnalyticsKPIItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class HeadcountForecastResponse(BaseModel):
    """Headcount forecast response."""

    current_headcount: int = 0
    ai_forecast_headcount: int = 0
    growth_pct: Optional[float] = None
    hiring_impact: int = 0
    attrition_impact: int = 0
    forecast: list[HeadcountForecastItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class HiringDemandResponse(BaseModel):
    """Hiring demand response."""

    open_positions: int = 0
    hiring_velocity: Optional[str] = None
    hiring_cost: Optional[str] = None
    time_to_fill: Optional[str] = None
    demand: list[HiringDemandItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class PayrollTrendResponse(BaseModel):
    """Payroll trend response."""

    monthly_payroll_cost: float = 0.0
    forecast_payroll_cost: Optional[float] = None
    overtime_cost: float = 0.0
    cost_savings: Optional[float] = None
    budget_variance: Optional[float] = None
    payroll_health_pct: Optional[float] = None
    has_data: bool = False
    trend: list[PayrollTrendItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class SkillGapResponse(BaseModel):
    """Skill gap analysis response."""

    total_skills_analyzed: int = 0
    critical_gaps_count: int = 0
    items: list[SkillGapItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class RecruitmentAnalyticsResponse(BaseModel):
    """Recruitment intelligence metrics."""

    pipeline_health: str = "NO_DATA"
    offer_acceptance_rate: Optional[float] = None
    time_to_hire: Optional[str] = None
    candidate_quality_score: Optional[float] = None
    open_positions: int = 0
    total_applications: int = 0
    sources: list[dict[str, Any]] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class PerformanceAnalyticsResponse(BaseModel):
    """Performance intelligence metrics."""

    top_performers_count: int = 0
    low_performers_count: int = 0
    kpi_achievement_pct: Optional[float] = None
    promotion_readiness_pct: Optional[float] = None
    avg_rating: Optional[float] = None
    active_goals: int = 0
    completed_reviews: int = 0
    items: list[dict[str, Any]] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class WorkforceAnalyticsResponse(BaseModel):
    """Workforce intelligence metrics."""

    utilization_rate: Optional[float] = None
    productivity_score: Optional[float] = None
    workforce_health: Optional[float] = None
    active_employees: int = 0

    model_config = ConfigDict(from_attributes=True)


class HealthAnalyticsResponse(BaseModel):
    """Employee health analytics metrics."""

    burnout_risk_count: int = 0
    wellbeing_score: Optional[float] = None
    workload_balance: str = "NO_DATA"

    model_config = ConfigDict(from_attributes=True)


class ComplianceAnalyticsResponse(BaseModel):
    """Compliance analytics metrics."""

    compliance_score: Optional[float] = None
    open_risks_count: int = 0
    missing_docs_count: int = 0
    audit_readiness_pct: Optional[float] = None

    model_config = ConfigDict(from_attributes=True)


class AttritionPredictionResponse(BaseModel):
    """Attrition prediction metrics."""

    high_risk_count: int = 0
    flight_risk_score: Optional[float] = None
    attrition_rate: Optional[float] = None
    department_attrition: list[dict[str, Any]] = Field(default_factory=list)
    items: list[AttritionRiskItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class ExecutiveSummaryResponse(BaseModel):
    """Executive summary payload."""

    executive_summary: str = ""
    total_insights: int = 0
    key_insights: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    opportunities: list[str] = Field(default_factory=list)
    recommended_actions: list[str] = Field(default_factory=list)
    priority_recommendations: list[str] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


# Request Payloads
class AnalyticsGeneratePayload(BaseModel):
    """Payload to trigger new analytics computation."""

    department_id: Optional[uuid.UUID] = None
    date_range: Optional[str] = None


class AnalyticsPredictPayload(BaseModel):
    """Payload to run predictive model simulation."""

    forecast_months: int = Field(6, ge=1, le=24, description="Forecast horizon in months (1-24)")
    department_id: Optional[uuid.UUID] = None
