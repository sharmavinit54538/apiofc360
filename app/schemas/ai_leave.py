"""Pydantic schemas for AI Leave Assistant module APIs (/api/v1/ai/leave/* and /api/v1/ai/leave-assistant/*)."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any, List, Optional

from pydantic import BaseModel, ConfigDict, Field


class LeaveDashboardResponse(BaseModel):
    """Leave Dashboard KPIs."""

    pending_leave_requests: int = Field(0, description="Count of pending leave applications")
    approved_requests: int = Field(0, description="Count of approved leave applications")
    rejected_requests: int = Field(0, description="Count of rejected leave applications")
    approval_suggestions_count: int = Field(0, description="Count of ready AI approval recommendations")
    leave_conflicts_count: int = Field(0, description="Count of detected leave conflicts")
    team_availability_percentage: Optional[float] = Field(
        None, description="Current team availability percentage rate or null when no employees exist"
    )
    average_approval_time_hours: Optional[float] = Field(
        None, description="Average leave approval response time in hours when reviewed requests exist"
    )
    employees_on_leave_today: int = Field(0, description="Count of employees currently on active leave today")

    model_config = ConfigDict(from_attributes=True)


class ForecastItem(BaseModel):
    """Leave forecast data point."""

    period_label: str
    expected_leave_days: float = 0.0
    scheduled_requests: int = 0
    conflicts_count: int = 0
    peak_risk_level: str = Field("LOW", description="HIGH | MEDIUM | LOW | NO_DATA")
    affected_department: Optional[str] = None
    forecast_date: Optional[date] = None
    confirmed_employee_absences: int = 0
    pending_requests: int = 0
    predicted_additional_absences: Optional[float] = None
    confirmed_leave_days: float = 0.0
    department_breakdown: dict[str, float] = Field(default_factory=dict)
    expected_available_workforce: Optional[float] = None
    potential_staffing_shortage: Optional[bool] = None

    model_config = ConfigDict(from_attributes=True)


class LeaveForecastResponse(BaseModel):
    """Leave Forecast series across upcoming weeks or months."""

    period: str = "Next 12 Weeks"
    group_by: str = "weekly"
    has_data: bool = False
    data: list[ForecastItem] = Field(default_factory=list)
    status: str = "INSUFFICIENT_DATA"
    methodology: str = "Observed approved and pending requests; historical prediction requires sufficient prior data."
    historical_request_count: int = 0
    data_coverage: dict[str, Any] = Field(default_factory=dict)
    prediction_uncertainty: Optional[str] = None
    last_updated: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class LeaveTypeDistributionItem(BaseModel):
    """Single leave type count & percentage."""

    leave_type: str
    count: int = 0
    percentage: float = 0.0
    days_taken: float = 0.0

    model_config = ConfigDict(from_attributes=True)


class LeaveDistributionResponse(BaseModel):
    """Leave Type Distribution breakdown."""

    total_leaves: int = 0
    has_data: bool = False
    distribution: list[LeaveTypeDistributionItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class ApprovalSuggestionItem(BaseModel):
    """AI / Policy Leave Approval suggestion record."""

    leave_request_id: uuid.UUID
    employee_id: uuid.UUID
    employee_name: str
    department: str
    leave_type: str
    start_date: str
    end_date: str
    total_days: float
    recommendation: str = Field(..., description="RECOMMEND_APPROVAL | RECOMMEND_REJECTION | MANUAL_REVIEW_REQUIRED | ANALYSIS_UNAVAILABLE")
    confidence_score: Optional[float] = Field(None, ge=0.0, le=100.0)
    analysis_source: str = Field("DETERMINISTIC_ONLY", description="AI | DETERMINISTIC_ONLY | UNAVAILABLE")
    final_approval_required: bool = True
    reason: str
    leave_balance_remaining: Optional[float] = None
    team_availability_pct: Optional[float] = None

    model_config = ConfigDict(from_attributes=True)


class LeaveApprovalSuggestionsResponse(BaseModel):
    """AI Leave Approval Suggestions list."""

    total_pending: int = 0
    items: list[ApprovalSuggestionItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class ConflictItem(BaseModel):
    """Leave conflict entry."""

    id: uuid.UUID
    conflict_type: str = Field(
        ...,
        description="SAME_TEAM_OVERLAP | CRITICAL_RESOURCE_UNAVAILABLE | MANAGER_UNAVAILABLE | HOLIDAY_OVERLAP | BLACKOUT_PERIOD",
    )
    severity: str = Field("MEDIUM", description="HIGH | MEDIUM | LOW")
    affected_employees: list[str] = Field(default_factory=list)
    description: str
    suggested_resolution: str

    model_config = ConfigDict(from_attributes=True)


class LeaveConflictsResponse(BaseModel):
    """Leave conflicts detection list."""

    total_conflicts: int = 0
    items: list[ConflictItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class TeamAvailabilityResponse(BaseModel):
    """Team Availability Analysis metrics."""

    total_employees: int = 0
    target_date: Optional[date] = None
    available_count: int = 0
    on_leave_count: int = 0
    availability_percentage: Optional[float] = None
    department_breakdown: list[dict[str, Any]] = Field(default_factory=list)
    shift_breakdown: list[dict[str, Any]] = Field(default_factory=list)
    status: str = "NOT_APPLICABLE"
    scheduled_employees: int = 0
    scheduled_capacity: float = 0.0
    available_capacity: float = 0.0
    approved_full_day_leave: int = 0
    approved_half_day_leave: int = 0
    pending_leave: int = 0
    pending_capacity_impact: float = 0.0
    projected_availability_percentage: Optional[float] = None
    weekly_offs: int = 0
    holidays: int = 0
    unknown_schedule: int = 0
    actual_present: int = 0
    unknown_attendance: int = 0
    calculated_at: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class TrendItem(BaseModel):
    """Leave trend data point."""

    label: str
    leave_count: int = 0
    days_sum: float = 0.0

    model_config = ConfigDict(from_attributes=True)


class LeaveTrendsResponse(BaseModel):
    """Leave Trends breakdown across time periods."""

    period: str = "Monthly"
    has_data: bool = False
    data: list[TrendItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class LeaveAnalyticsResponse(BaseModel):
    """Leave Analytics Summary."""

    overall_availability_rate: Optional[float] = None
    peak_months: list[str] = Field(default_factory=list)
    avg_duration_days: Optional[float] = None
    average_approval_time_hours: Optional[float] = None
    type_distribution: list[dict[str, Any]] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class LeaveRequestDetailResponse(BaseModel):
    """Detailed Leave Request payload."""

    id: uuid.UUID
    employee_id: uuid.UUID
    employee_name: str
    department: str
    leave_type: str
    start_date: str
    end_date: str
    total_days: float
    reason: str
    status: str
    rejection_reason: Optional[str] = None
    created_at: str

    model_config = ConfigDict(from_attributes=True)


# ── Unified Leave Assistant Dashboard & Self-Service Schemas ──────────────────


class LeaveAssistantKPIItem(BaseModel):
    """Unified KPI card item matching frontend AIModulePage & selector expectations."""

    key: str
    label: str
    score: Any = None
    value: Any = None
    trend: Optional[float] = None
    hint: Optional[str] = None
    icon: str = "FileText"
    invert: bool = False
    available: bool = False


class LeaveBalanceCardItem(BaseModel):
    """Employee leave balance breakdown derived from PostgreSQL policies/balances."""

    leave_type: str
    allocated_days: float = 0.0
    carried_forward_days: float = 0.0
    used_days: float = 0.0
    pending_days: float = 0.0
    remaining_days: float = 0.0
    carry_forward: bool = False
    configured_in_db: bool = True


class LeavePolicyRuleItem(BaseModel):
    """Company leave policy rule definition."""

    id: Optional[str] = None
    name: str
    leave_type: str
    days_allowed: float = 0.0
    min_advance_notice_days: int = 0
    max_team_absent_pct: float = 100.0
    check_holiday_roster_clash: bool = True
    sandwich_rule_enabled: bool = False
    auto_approve_enabled: bool = False
    max_auto_approve_days: float = 0.0
    description: Optional[str] = None


class LeaveCompanySettingsSummary(BaseModel):
    """Organization leave configuration rules."""

    leave_year_start_month: int = 1
    allow_half_day_leave: bool = True
    allow_negative_balance: bool = False
    require_manager_approval: bool = True
    max_consecutive_leave_days: int = 30
    carry_forward_enabled: bool = True
    carry_forward_limit: int = 10
    leave_encashment_enabled: bool = False
    working_days: list[str] = Field(default_factory=list)
    weekly_offs: list[str] = Field(default_factory=list)
    configured: bool = False


class LeaveHolidayItem(BaseModel):
    """Company holiday record."""

    id: Optional[str] = None
    name: str
    holiday_date: str
    day_of_week: str
    holiday_type: str = "COMPANY"


class UpcomingLeaveItem(BaseModel):
    """Upcoming or active leave request."""

    id: str
    employee_id: str
    employee_name: str
    department: str
    leave_type: str
    start_date: str
    end_date: str
    total_days: float
    status: str


class LeaveChatHistoryItem(BaseModel):
    """Persisted AI Leave Assistant interaction record."""

    id: str
    prompt: str
    response: str
    model_name: Optional[str] = None
    tokens_used: int = 0
    created_at: str


class LeaveChatHistoryResponse(BaseModel):
    """Paginated AI Leave Assistant conversation history."""

    total: int = 0
    page: int = 1
    limit: int = 20
    items: list[LeaveChatHistoryItem] = Field(default_factory=list)


class LeaveEligibilityRequest(BaseModel):
    """Payload to verify leave eligibility against real policies, balances, holidays, and overlaps."""

    leave_type: str = Field(..., min_length=2, max_length=60)
    start_date: date
    end_date: date
    employee_id: Optional[uuid.UUID] = None
    is_half_day: bool = False


class LeaveEligibilityResponse(BaseModel):
    """Real policy validation result without bypassing approval rules."""

    eligible: bool
    leave_type: str
    start_date: str
    end_date: str
    requested_calendar_days: float = 0.0
    working_days_count: int = 0
    available_balance: float = 0.0
    pending_reserved_days: float = 0.0
    remaining_after_request: float = 0.0
    requires_manager_approval: bool = True
    manager_on_leave: bool = False
    team_overlap_count: int = 0
    holidays_in_range: list[LeaveHolidayItem] = Field(default_factory=list)
    weekly_offs_in_range: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    ai_note: Optional[str] = None


class LeaveAssistantChatRequest(BaseModel):
    """Payload for grounded AI Leave Assistant policy & leave Q&A."""

    query: str = Field(..., min_length=2, max_length=2000)


class LeaveAssistantChatResponse(BaseModel):
    """Persisted AI Leave Assistant response."""

    id: str
    query: str
    answer: str
    model: str
    tokens_used: int = 0
    created_at: str
    grounded_policies_count: int = 0
    grounded_holidays_count: int = 0


class LeaveAssistantDashboardResponse(BaseModel):
    """Unified payload returned by GET /api/v1/ai/leave-assistant."""

    has_data: bool = False
    scope: str
    role: str
    can_approve: bool = False
    can_view_team: bool = False
    lastUpdated: Optional[str] = None
    summary: dict[str, Any] = Field(default_factory=dict)
    kpis: list[LeaveAssistantKPIItem] = Field(default_factory=list)
    forecast: list[dict[str, Any]] = Field(default_factory=list)
    distribution: list[dict[str, Any]] = Field(default_factory=list)
    balances: list[LeaveBalanceCardItem] = Field(default_factory=list)
    comp_off_available_days: float = 0.0
    policies: list[LeavePolicyRuleItem] = Field(default_factory=list)
    settings: LeaveCompanySettingsSummary = Field(default_factory=LeaveCompanySettingsSummary)
    upcoming_leaves: list[UpcomingLeaveItem] = Field(default_factory=list)
    upcoming_holidays: list[LeaveHolidayItem] = Field(default_factory=list)
    pending_suggestions: list[ApprovalSuggestionItem] = Field(default_factory=list)
    conflicts: list[ConflictItem] = Field(default_factory=list)
    team_availability: Optional[TeamAvailabilityResponse] = None
    utilization_analytics: Optional[LeaveAnalyticsResponse] = None
    trends: list[TrendItem] = Field(default_factory=list)
    chat_history: list[LeaveChatHistoryItem] = Field(default_factory=list)
    ai_provider_available: bool = False

    model_config = ConfigDict(from_attributes=True)


# Request Models
class AnalyzeLeaveRequestPayload(BaseModel):
    """Payload to analyze a leave request."""

    leave_request_id: uuid.UUID


class ForecastLeaveRequestPayload(BaseModel):
    """Payload to forecast leave demand."""

    department_id: Optional[uuid.UUID] = None
    weeks_ahead: int = Field(12, ge=1, le=52)
    days_ahead: Optional[int] = Field(None, ge=1, le=90)
    start_date: Optional[date] = None
    end_date: Optional[date] = None


class GenerateSuggestionsPayload(BaseModel):
    """Payload to generate AI approval suggestions."""

    department_id: Optional[uuid.UUID] = None


class DetectConflictsPayload(BaseModel):
    """Payload to detect leave conflicts."""

    department_id: Optional[uuid.UUID] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
