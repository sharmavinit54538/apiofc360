"""Pydantic schemas for Leave Requests and Balances."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Optional, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator


class LeaveRequestBase(BaseModel):
    leave_type: str = Field(..., description="Type of leave, e.g. Sick Leave, Casual Leave, Vacation Leave")
    start_date: date = Field(..., description="Start date of leave")
    end_date: date = Field(..., description="End date of leave")
    total_days: Optional[Decimal] = Field(None, ge=0.5, le=365, description="Total days requested (computed server-side)")
    reason: str = Field(..., min_length=5, description="Reason for taking leave")
    duration_type: Literal["FULL_DAY", "HALF_DAY", "FIRST_HALF", "SECOND_HALF"] = Field(
        default="FULL_DAY", description="Leave duration type"
    )
    half_day_dates: Optional[list[date]] = Field(
        default=None, description="Specific dates that are half-days (for multi-day leaves with mixed durations)"
    )


class LeaveRequestCreate(LeaveRequestBase):
    pass


class LeaveApprovalRequest(BaseModel):
    status: Literal["APPROVED", "REJECTED"]
    rejection_reason: Optional[str] = Field(default=None, validate_default=True)

    @field_validator("rejection_reason")
    @classmethod
    def require_rejection_reason(cls, value: str | None, info: ValidationInfo) -> str | None:
        if info.data.get("status") == "REJECTED":
            reason = (value or "").strip()
            if len(reason) < 3:
                raise ValueError("rejection_reason must be at least 3 characters for rejection")
            return reason
        return None


class LeaveRequestResponse(LeaveRequestBase):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_id: uuid.UUID
    employee_name: str = ""
    department: Optional[str] = None
    total_days: Decimal = Field(..., description="Total days approved/requested")
    status: str
    approved_by_id: Optional[uuid.UUID] = None
    rejection_reason: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    duration_type: Literal["FULL_DAY", "HALF_DAY", "FIRST_HALF", "SECOND_HALF"] = "FULL_DAY"
    half_day_dates: Optional[list[date]] = None


class LeaveAttachmentSummary(BaseModel):
    """Authorized supporting document metadata attached to a leave request."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    original_filename: str
    mime_type: str
    file_size: int
    description: Optional[str] = None
    is_medical: bool = False
    created_at: Optional[datetime] = None
    download_url: Optional[str] = None


class LeaveTimelineEvent(BaseModel):
    """Chronological lifecycle event for leave requests and reassignments."""
    event_type: str
    title: str
    actor_name: Optional[str] = None
    actor_role: Optional[str] = None
    previous_status: Optional[str] = None
    new_status: Optional[str] = None
    reason: Optional[str] = None
    previous_executive_name: Optional[str] = None
    new_executive_name: Optional[str] = None
    timestamp: Optional[datetime] = None


class ReportingExecutiveInfo(BaseModel):
    """Safe display fields for an active Reporting Executive."""
    id: uuid.UUID
    employee_code: Optional[str] = None
    full_name: str
    designation: Optional[str] = None
    department: Optional[str] = None
    profile_photo_url: Optional[str] = None
    company_email: Optional[str] = None
    is_active: bool = True


class LeaveApproverContextResponse(BaseModel):
    """Current applicant's approval-routing context returned to /dashboard/leaves."""
    applicant_role: str
    requires_reporting_executive: bool
    can_apply_leave: bool
    blocking_reason: Optional[str] = None
    reporting_executive: Optional[ReportingExecutiveInfo] = None


class ExecutiveLeaveApprovalSummary(BaseModel):
    """Real backend KPI counts for the Executive Leave Approvals dashboard."""
    pending_approvals: int = 0
    approved_this_month: int = 0
    rejected_this_month: int = 0
    total_requests: int = 0


class LeaveRequestDetailResponse(LeaveRequestResponse):
    """Enhanced leave request response with reviewer, routing, and timeline details."""
    employee_code: Optional[str] = None
    employee_designation: Optional[str] = None
    profile_photo_url: Optional[str] = None
    applicant_role: Optional[str] = None
    assigned_approver_id: Optional[uuid.UUID] = None
    assigned_executive_id: Optional[uuid.UUID] = None
    assigned_executive_name: Optional[str] = None
    assigned_executive_designation: Optional[str] = None
    assigned_executive_department: Optional[str] = None
    reviewed_by_id: Optional[uuid.UUID] = None
    reviewed_by: Optional[str] = None
    reviewed_by_name: Optional[str] = None
    reviewed_by_role: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    submitted_at: Optional[datetime] = None
    attachments: list[LeaveAttachmentSummary] = Field(default_factory=list)
    timeline: list[LeaveTimelineEvent] = Field(default_factory=list)

    @field_validator("reviewed_by", mode="before")
    @classmethod
    def _coerce_reviewed_by(cls, v):
        if v is None or isinstance(v, str):
            return v
        name = getattr(v, "name", None)
        return str(name).strip() if name else None


class LeaveBalanceResponse(BaseModel):
    leave_type: str
    total_days: float
    used_days: float
    remaining_days: float
    pending_days: float = 0
    available_days: float = 0


class LeaveBalanceDetailResponse(BaseModel):
    """Comprehensive leave balance with all components."""
    leave_type: str
    opening_balance: Decimal
    annual_entitlement: Decimal
    accrued_leaves: Decimal
    carry_forward_balance: Decimal
    manual_credits: Decimal
    used_leaves: Decimal
    pending_reserved_leaves: Decimal
    expired_leaves: Decimal
    encashment_deductions: Decimal
    remaining_balance: Decimal
    available_balance: Decimal


class LeaveEmployeeItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_code: str
    full_name: str
    department: str
    designation: str
