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


class LeaveRequestDetailResponse(LeaveRequestResponse):
    """Enhanced leave request response with reviewer details."""
    employee_code: Optional[str] = None
    reviewed_by_id: Optional[uuid.UUID] = None
    reviewed_by_name: Optional[str] = None
    reviewed_at: Optional[datetime] = None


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
