"""Pydantic schemas and security context protocol for OFC360 AI Assistant tools."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any, Literal, Optional, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field


@runtime_checkable
class AISecurityContextProtocol(Protocol):
    """Protocol representing the verified security context injected into all AI tools."""

    user_id: uuid.UUID
    company_id: Optional[uuid.UUID]
    operational_role: str
    is_super_admin: bool
    employee_id: Optional[uuid.UUID]
    employee_code: Optional[str]
    employee_name: Optional[str]
    department_id: Optional[uuid.UUID]
    department_name: Optional[str]
    company_name: Optional[str]
    company_timezone: str
    permissions: frozenset[str]
    manager_flags: dict[str, bool]
    team_employee_ids: Optional[frozenset[uuid.UUID]]
    request_id: str

    def has_permission(self, *codes: str) -> bool: ...

    def visible_employee_scope(self) -> Any: ...

    def can_access_org_directory(self) -> bool: ...

    def can_access_payroll_org(self) -> bool: ...

    def can_access_individual_salaries(self) -> bool: ...

    def can_access_manager_payslips(self) -> bool: ...

    def can_access_terminations(self) -> bool: ...

    def can_access_confidential_docs(self) -> bool: ...

    def can_access_recruitment(self) -> bool: ...

    def can_access_assets_org(self) -> bool: ...

    def can_access_tickets_scope(self) -> str: ...

    def can_access_org_settings(self) -> bool: ...


class BaseToolInput(BaseModel):
    """Strict base schema forbidding extra fields such as tenant or role overrides."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PaginationInput(BaseToolInput):
    """Standard bounded pagination parameters for list/search tools."""

    page: int = Field(1, ge=1, le=100)
    limit: int = Field(20, ge=1, le=50)


class PaginationMeta(BaseModel):
    """Deterministic pagination metadata."""

    page: int
    limit: int
    total: int
    total_pages: int
    has_more: bool


class ToolTable(BaseModel):
    """Structured table payload emitted by read-only tools."""

    title: str
    headers: list[str]
    rows: list[list[Any]]
    total: Optional[int] = None


class ToolChart(BaseModel):
    """Structured chart payload emitted by read-only tools."""

    title: str
    chart_type: str = "bar"
    data: list[dict[str, Any]] = Field(default_factory=list)


class ToolCitation(BaseModel):
    """Grounded policy document citation."""

    document: str
    section: str = "General"
    snippet: Optional[str] = None
    page: Optional[int] = 1


class ToolExecutionOutput(BaseModel):
    """Canonical output envelope returned by every AI Assistant tool."""

    status: Literal["ok", "empty", "denied", "ambiguous", "partial", "error"]
    module: str
    tool_name: str
    as_of: str
    summary: str
    data: dict[str, Any] = Field(default_factory=dict)
    tables: list[ToolTable] = Field(default_factory=list)
    charts: list[ToolChart] = Field(default_factory=list)
    citations: list[ToolCitation] = Field(default_factory=list)
    pagination: Optional[PaginationMeta] = None
    warnings: list[str] = Field(default_factory=list)
    disambiguation_options: list[dict[str, Any]] = Field(default_factory=list)
    result_count: int = 0


# ---------------------------------------------------------------------------
# Workforce / Modules 1-4 Input Schemas
# ---------------------------------------------------------------------------


class EmployeesListInput(PaginationInput):
    department: Optional[str] = Field(None, max_length=100)
    status: Optional[str] = Field(None, max_length=50)
    employment_type: Optional[str] = Field(None, max_length=50)
    manager_name: Optional[str] = Field(None, max_length=120)
    joined_from: Optional[date] = None
    joined_to: Optional[date] = None
    search: Optional[str] = Field(None, max_length=120)
    sort_by: Literal["name", "joining_date", "department", "employee_id", "status"] = "name"
    sort_order: Literal["asc", "desc"] = "asc"


class EmployeesSearchInput(PaginationInput):
    query: str = Field(..., min_length=1, max_length=120)
    disambiguate: bool = False


class EmployeeGetProfileInput(BaseToolInput):
    employee_id: Optional[str] = Field(None, max_length=64)
    name: Optional[str] = Field(None, max_length=120)
    mine: bool = False


class EmployeesCountInput(BaseToolInput):
    department: Optional[str] = Field(None, max_length=100)
    status: Optional[str] = Field(None, max_length=50)
    employment_type: Optional[str] = Field(None, max_length=50)
    joined_from: Optional[date] = None
    joined_to: Optional[date] = None


class DepartmentsListInput(PaginationInput):
    search: Optional[str] = Field(None, max_length=100)
    status: Optional[str] = Field(None, max_length=30)
    include_designations: bool = False


class DepartmentsDistributionInput(BaseToolInput):
    manager_name: Optional[str] = Field(None, max_length=120)
    manager_id: Optional[str] = Field(None, max_length=64)
    department: Optional[str] = Field(None, max_length=100)
    include_reporting_tree: bool = True


class DesignationsListInput(PaginationInput):
    search: Optional[str] = Field(None, max_length=100)
    department: Optional[str] = Field(None, max_length=100)


class RecruitmentListJobsInput(PaginationInput):
    status: Optional[str] = Field(None, max_length=30)
    department: Optional[str] = Field(None, max_length=100)
    search: Optional[str] = Field(None, max_length=120)


class RecruitmentPipelineSummaryInput(PaginationInput):
    job_id: Optional[str] = Field(None, max_length=64)
    department: Optional[str] = Field(None, max_length=100)
    stage: Optional[str] = Field(None, max_length=40)
    include_interviews: bool = True
    include_offers: bool = True
    include_requisitions: bool = True


class OnboardingListPendingInput(PaginationInput):
    category: Optional[str] = Field(None, max_length=30)
    employee_id: Optional[str] = Field(None, max_length=64)
    include_upcoming_joiners: bool = True


class OnboardingJoiningSummaryInput(PaginationInput):
    joined_from: Optional[date] = None
    joined_to: Optional[date] = None
    department: Optional[str] = Field(None, max_length=100)
    include_upcoming: bool = True


# ---------------------------------------------------------------------------
# Time & Pay / Modules 5-7 Input Schemas
# ---------------------------------------------------------------------------


class AttendanceDailySummaryInput(BaseToolInput):
    target_date: Optional[date] = None
    department: Optional[str] = Field(None, max_length=100)


class AttendanceListAbsentInput(PaginationInput):
    target_date: Optional[date] = None
    department: Optional[str] = Field(None, max_length=100)


class AttendanceListLateInput(PaginationInput):
    target_date: Optional[date] = None
    department: Optional[str] = Field(None, max_length=100)
    mode: Literal["late", "missing_checkout", "both"] = "both"


class AttendanceEmployeeHistoryInput(PaginationInput):
    employee_id: Optional[str] = Field(None, max_length=64)
    employee_name: Optional[str] = Field(None, max_length=120)
    mine: bool = False
    department: Optional[str] = Field(None, max_length=100)
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    group_by: Literal["day", "department"] = "day"


class LeaveListPendingInput(PaginationInput):
    department: Optional[str] = Field(None, max_length=100)
    leave_type: Optional[str] = Field(None, max_length=50)
    employee_id: Optional[str] = Field(None, max_length=64)


class LeaveListCurrentInput(PaginationInput):
    status: Optional[str] = Field("APPROVED", max_length=30)
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    department: Optional[str] = Field(None, max_length=100)
    include_department_summary: bool = True


class LeaveGetBalanceInput(BaseToolInput):
    employee_id: Optional[str] = Field(None, max_length=64)
    employee_name: Optional[str] = Field(None, max_length=120)
    mine: bool = False
    year: Optional[int] = Field(None, ge=2020, le=2100)


class PayrollGetRunStatusInput(BaseToolInput):
    period_month: Optional[int] = Field(None, ge=1, le=12)
    period_year: Optional[int] = Field(None, ge=2020, le=2100)


class PayrollListPendingPaymentsInput(PaginationInput):
    period_month: Optional[int] = Field(None, ge=1, le=12)
    period_year: Optional[int] = Field(None, ge=2020, le=2100)
    payment_status: Optional[str] = Field(None, max_length=30)
    department: Optional[str] = Field(None, max_length=100)


class PayrollGetOwnPayslipsInput(PaginationInput):
    period_month: Optional[int] = Field(None, ge=1, le=12)
    period_year: Optional[int] = Field(None, ge=2020, le=2100)


# ---------------------------------------------------------------------------
# Operations, Analytics & Platform / Modules 8-16 Input Schemas
# ---------------------------------------------------------------------------


class PerformanceListPendingReviewsInput(PaginationInput):
    status: Optional[str] = Field(None, max_length=30)
    department: Optional[str] = Field(None, max_length=100)
    include_goals: bool = True
    include_training: bool = True


class AssetsListAssignedInput(PaginationInput):
    status: Optional[str] = Field(None, max_length=40)
    department: Optional[str] = Field(None, max_length=100)
    category: Optional[str] = Field(None, max_length=100)
    employee_id: Optional[str] = Field(None, max_length=64)
    mine: bool = False
    include_department_summary: bool = True


class AssetsListPendingReturnsInput(PaginationInput):
    department: Optional[str] = Field(None, max_length=100)


class DocumentsListPendingInput(PaginationInput):
    status: Optional[str] = Field("PENDING", max_length=30)
    document_type: Optional[str] = Field(None, max_length=100)
    department: Optional[str] = Field(None, max_length=100)
    employee_id: Optional[str] = Field(None, max_length=64)
    mine: bool = False
    include_missing_mandatory: bool = True


class DocumentsListExpiringInput(PaginationInput):
    within_days: int = Field(30, ge=0, le=365)
    include_already_expired: bool = True
    department: Optional[str] = Field(None, max_length=100)


class ResignationListActiveInput(PaginationInput):
    status: Optional[str] = Field(None, max_length=40)
    department: Optional[str] = Field(None, max_length=100)
    include_withdrawn: bool = False


class NoticePeriodListActiveInput(PaginationInput):
    department: Optional[str] = Field(None, max_length=100)
    ending_within_days: Optional[int] = Field(None, ge=0, le=365)


class TerminationListInProgressInput(PaginationInput):
    status: Optional[str] = Field(None, max_length=30)
    exit_type: Optional[str] = Field(None, max_length=40)
    department: Optional[str] = Field(None, max_length=100)


class OffboardingListPendingInput(PaginationInput):
    stage: Optional[str] = Field(None, max_length=50)
    department: Optional[str] = Field(None, max_length=100)


class SupportListTicketsInput(PaginationInput):
    status: Optional[str] = Field(None, max_length=30)
    priority: Optional[str] = Field(None, max_length=20)
    category: Optional[str] = Field(None, max_length=50)
    assigned_to_me: bool = False
    sla_breached: Optional[bool] = None
    search: Optional[str] = Field(None, max_length=120)


class OrganizationGetSettingsInput(BaseToolInput):
    topic: Optional[str] = Field(None, max_length=50)
    policy_query: Optional[str] = Field(None, max_length=200)


class AnalyticsWorkforceSummaryInput(BaseToolInput):
    target_date: Optional[date] = None
    department: Optional[str] = Field(None, max_length=100)


class PlatformGetSummaryInput(BaseToolInput):
    include_plan_breakdown: bool = True


TOOL_INPUT_SCHEMAS: dict[str, type[BaseModel]] = {
    "employees.list": EmployeesListInput,
    "employees.search": EmployeesSearchInput,
    "employees.get_profile": EmployeeGetProfileInput,
    "employees.count": EmployeesCountInput,
    "departments.list": DepartmentsListInput,
    "departments.distribution": DepartmentsDistributionInput,
    "designations.list": DesignationsListInput,
    "recruitment.list_jobs": RecruitmentListJobsInput,
    "recruitment.pipeline_summary": RecruitmentPipelineSummaryInput,
    "onboarding.list_pending": OnboardingListPendingInput,
    "onboarding.joining_summary": OnboardingJoiningSummaryInput,
    "attendance.daily_summary": AttendanceDailySummaryInput,
    "attendance.list_absent": AttendanceListAbsentInput,
    "attendance.list_late": AttendanceListLateInput,
    "attendance.employee_history": AttendanceEmployeeHistoryInput,
    "leave.list_pending": LeaveListPendingInput,
    "leave.list_current": LeaveListCurrentInput,
    "leave.get_balance": LeaveGetBalanceInput,
    "payroll.get_run_status": PayrollGetRunStatusInput,
    "payroll.list_pending_payments": PayrollListPendingPaymentsInput,
    "payroll.get_own_payslips": PayrollGetOwnPayslipsInput,
    "performance.list_pending_reviews": PerformanceListPendingReviewsInput,
    "assets.list_assigned": AssetsListAssignedInput,
    "assets.list_pending_returns": AssetsListPendingReturnsInput,
    "documents.list_pending": DocumentsListPendingInput,
    "documents.list_expiring": DocumentsListExpiringInput,
    "resignation.list_active": ResignationListActiveInput,
    "notice_period.list_active": NoticePeriodListActiveInput,
    "termination.list_in_progress": TerminationListInProgressInput,
    "offboarding.list_pending": OffboardingListPendingInput,
    "support.list_tickets": SupportListTicketsInput,
    "organization.get_settings": OrganizationGetSettingsInput,
    "analytics.workforce_summary": AnalyticsWorkforceSummaryInput,
    "platform.get_summary": PlatformGetSummaryInput,
}
