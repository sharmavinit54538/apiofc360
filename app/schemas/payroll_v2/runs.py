"""Pydantic schemas for Payroll Runs (v1 & v2)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, List, Optional
from pydantic import Field, field_validator

from app.schemas.payroll_v2.common import PayrollBaseModel
from app.schemas.payroll_v2.payment_batches import _coerce_date_value


class PayrollRunCreateRequest(PayrollBaseModel):
    """Payload to trigger a new payroll run for a period."""
    period_id: str = Field(..., alias="periodId")
    currency: Optional[str] = Field(None, min_length=3, max_length=3)
    country_code: Optional[str] = Field(None, min_length=2, max_length=2)
    fx_rate_to_base: Optional[Decimal] = Field(None, gt=0)
    fx_rate_source: str = Field("MANUAL", max_length=100)
    fx_rate_as_of: Optional[datetime] = None
    statutory_rules: Optional[dict[str, Any]] = None


class PayrollRunApproveRequest(PayrollBaseModel):
    """Payload to approve a payroll run."""
    comments: Optional[str] = Field(None)


class PayrollRunFinalizeRequest(PayrollBaseModel):
    """Payload to finalize and optionally lock a payroll run."""
    notes: Optional[str] = Field(None)
    lock: bool = Field(True)


class PayrollRunRejectRequest(PayrollBaseModel):
    """Payload to reject a payroll run — reason required."""
    reason: str = Field(..., description="Mandatory reason for rejection")
    comments: Optional[str] = Field(None)


class PayrollRunSendBackRequest(PayrollBaseModel):
    """Payload to send back a payroll run for correction."""
    reason: Optional[str] = Field(None)
    comments: Optional[str] = Field(None)


class PayrollRunPayslipGenerateRequest(PayrollBaseModel):
    """Payload for batch payslip generation."""
    employee_ids: Optional[List[str]] = Field(default_factory=list, alias="employeeIds")
    force: bool = Field(False)
    format: str = Field("pdf")
    allow_draft: bool = Field(False, alias="allowDraft")


class HeldEmployeeItem(PayrollBaseModel):
    employee_id: str = Field(..., alias="employeeId")
    reason: Optional[str] = Field(None)


class PayrollRunPaymentBatchCreateRequest(PayrollBaseModel):
    """Payload to create a payment batch from a finalized payroll run."""
    source_account_id: str = Field(..., alias="sourceAccountId")
    payment_mode: str = Field(..., alias="paymentMode")  # NEFT | RTGS | IMPS | UPI
    held_employee_ids: Optional[List[HeldEmployeeItem]] = Field(default_factory=list, alias="heldEmployeeIds")
    payment_date: Optional[date] = Field(None, alias="paymentDate")
    notes: Optional[str] = Field(None)

    @field_validator("payment_mode")
    @classmethod
    def validate_mode(cls, v: str) -> str:
        mode = v.upper()
        if mode not in ("NEFT", "RTGS", "IMPS", "UPI"):
            raise ValueError("paymentMode must be one of: NEFT, RTGS, IMPS, UPI")
        return mode

    @field_validator("payment_date", mode="before")
    @classmethod
    def parse_payment_date(cls, v: Any) -> Optional[date]:
        return _coerce_date_value(v)


class PayrollRunEmployeeResponse(PayrollBaseModel):
    id: str
    run_id: str
    employee_id: str
    gross_earnings_paise: int
    total_deductions_paise: int
    net_pay_paise: int
    paid_days: float
    lop_days: float
    validation_status: str
    validation_messages: Optional[List[str]] = None
    status: str
    gross_base_paise: int = 0
    total_deductions_base_paise: int = 0
    net_base_paise: int = 0
    earnings_breakup: Optional[dict[str, Any]] = None
    deductions_breakup: Optional[dict[str, Any]] = None


class PayrollRunResponse(PayrollBaseModel):
    id: str
    company_id: Optional[str] = None
    period_id: Optional[str] = None
    run_number: Optional[str] = None
    currency: str = "INR"
    base_currency: str = "INR"
    country_code: str = "IN"
    fx_rate_to_base: Decimal = Decimal("1")
    fx_rate_snapshot: Optional[dict[str, Any]] = None
    fx_rate_locked_at: Optional[datetime] = None
    statutory_rules_snapshot: Optional[dict[str, Any]] = None
    statutory_rule_version: str = "IN_LEGACY_STATUTORY_SERVICE"
    total_gross_base_paise: int = 0
    total_deductions_base_paise: int = 0
    total_net_base_paise: int = 0
    period_month: int
    period_year: int
    status: str
    total_employees: int
    total_gross: float
    total_deductions: float
    total_net: float
    total_gross_paise: int = 0
    total_deductions_paise: int = 0
    total_net_paise: int = 0
    validation_status: str = "PENDING"
    validation_errors: Optional[Any] = None
    validation_notes: Optional[str] = None
    is_locked: bool = False
    notes: Optional[str] = None
    comments: Optional[str] = None
    job_id: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class PayrollRunReviewRequest(PayrollBaseModel):
    comments: Optional[str] = Field(None, max_length=1000)


class PayrollValidationResolveRequest(PayrollBaseModel):
    action: str = Field("RESOLVED", pattern="^(RESOLVED|ACKNOWLEDGED|IGNORED)$")
    resolution_note: str = Field(..., min_length=3, max_length=1000)


class PayrollRunEmployeePaymentInput(PayrollBaseModel):
    employee_id: uuid.UUID = Field(..., alias="employeeId")
    amount_paise: Optional[int] = Field(None, ge=0, alias="amountPaise")
    payment_reference: str = Field(..., min_length=4, max_length=150, alias="paymentReference")
    bank_utr: Optional[str] = Field(None, max_length=150, alias="bankUtr")
    payment_mode: str = Field("BANK_TRANSFER", max_length=30, alias="paymentMode")
    payment_date: Optional[date] = Field(None, alias="paymentDate")
    status: str = Field("PAID", max_length=20)
    evidence_notes: Optional[str] = Field(None, max_length=1000, alias="evidenceNotes")
    failure_reason: Optional[str] = Field(None, max_length=500, alias="failureReason")


class PayrollRunMarkPaidRequest(PayrollBaseModel):
    payment_reference: Optional[str] = Field(None, min_length=4, max_length=150, alias="paymentReference")
    bank_utr: Optional[str] = Field(None, max_length=150, alias="bankUtr")
    payment_mode: str = Field("MANUAL_BANK", max_length=30, alias="paymentMode")
    payment_date: Optional[date] = Field(None, alias="paymentDate")
    amount_paise: Optional[int] = Field(None, ge=0, alias="amountPaise")
    evidence_notes: Optional[str] = Field(None, max_length=1000, alias="evidenceNotes")
    evidence_url: Optional[str] = Field(None, max_length=500, alias="evidenceUrl")
    employee_payments: Optional[List[PayrollRunEmployeePaymentInput]] = Field(None, alias="employeePayments")
