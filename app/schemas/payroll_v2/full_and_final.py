"""Pydantic schemas for Full & Final Settlement."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Optional
from pydantic import Field, field_validator, model_validator

from app.schemas.payroll_v2.common import PayrollBaseModel


ALLOWED_EXIT_TYPES = ("resignation", "termination", "retirement", "layoff", "contract_end", "contract_completion")


class ExitDetails(PayrollBaseModel):
    resignation_date: Optional[date] = Field(None, alias="resignationDate")
    last_working_date: date = Field(..., alias="lastWorkingDate")
    exit_type: str = Field(..., alias="exitType")
    reason: str = Field(...)
    notice_period_days_required: int = Field(..., alias="noticePeriodDaysRequired")
    notice_period_days_served: int = Field(..., alias="noticePeriodDaysServed")
    shortfall_days: int = Field(..., alias="shortfallDays")

    @field_validator("exit_type")
    @classmethod
    def validate_exit_type(cls, v: str) -> str:
        clean = v.lower().strip()
        if clean not in ALLOWED_EXIT_TYPES:
            raise ValueError(f"exitType must be one of: {', '.join(ALLOWED_EXIT_TYPES)}")
        return clean

    @model_validator(mode="after")
    def validate_resignation_date(self) -> "ExitDetails":
        if self.exit_type == "resignation" and self.resignation_date is None:
            raise ValueError("exitDetails.resignationDate is required for resignation exits.")
        if self.resignation_date is None:
            self.resignation_date = self.last_working_date
        return self


class FullAndFinalCreateRequest(PayrollBaseModel):
    employee_id: str = Field(..., alias="employeeId")
    exit_details: ExitDetails = Field(..., alias="exitDetails")
    remarks: Optional[str] = Field(None)


class FullAndFinalApproveRequest(PayrollBaseModel):
    remarks: Optional[str] = Field(None)


class FullAndFinalGratuityAuthorizeRequest(PayrollBaseModel):
    approved_amount_paise: int = Field(..., strict=True, gt=0, le=9223372036854775807)
    verified_wage_paise: int = Field(..., strict=True, gt=0, le=9223372036854775807)
    service_ref: str = Field(..., min_length=1, max_length=160)
    wage_ref: str = Field(..., min_length=1, max_length=160)
    policy_ref: str = Field(..., min_length=1, max_length=160)
    event_ref: Optional[str] = Field(None, max_length=160)
    beneficiary_ref: Optional[str] = Field(None, max_length=160)
    attested: bool = Field(..., strict=True)


class FullAndFinalFinalizeRequest(PayrollBaseModel):
    notes: Optional[str] = Field(None)


class FullAndFinalRejectRequest(PayrollBaseModel):
    reason: str = Field(..., min_length=2, description="Reason for rejection")


class FullAndFinalResponse(PayrollBaseModel):
    id: str
    employee_id: str
    company_id: Optional[str] = None
    resignation_date: date
    last_working_date: date
    exit_type: str
    reason: str
    notice_period_days_required: int
    notice_period_days_served: int
    shortfall_days: int
    status: str
    gross_earnings_paise: int = 0
    total_deductions_paise: int = 0
    net_payable_paise: int = 0
    paid_amount_paise: int = 0
    payment_status: str = "PENDING"
    payment_reference: Optional[str] = None
    payment_utr: Optional[str] = None
    payment_date: Optional[date] = None
    remarks: Optional[str] = None
    notes: Optional[str] = None
    statement_path: Optional[str] = None
    approved_by: Optional[str] = None
    approved_at: Optional[datetime] = None
    finalized_by: Optional[str] = None
    finalized_at: Optional[datetime] = None
    rejected_by: Optional[str] = None
    rejected_at: Optional[datetime] = None
    rejection_reason: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class FullAndFinalReviewRequest(PayrollBaseModel):
    remarks: Optional[str] = Field(None, max_length=500)


class FullAndFinalPaymentInitiateRequest(PayrollBaseModel):
    payment_reference: Optional[str] = Field(None, max_length=150)
    notes: Optional[str] = Field(None, max_length=1000)


class FullAndFinalPaymentConfirmRequest(PayrollBaseModel):
    payment_reference: str = Field(..., min_length=4, max_length=150)
    amount_paise: Optional[int] = Field(None, ge=0)
    payment_date: Optional[date] = None
    bank_utr: Optional[str] = Field(None, max_length=150)
    evidence_notes: Optional[str] = Field(None, max_length=1000)
