"""Pydantic schemas for Razorpay Payment Gateway integration."""

from __future__ import annotations

import re
import uuid
from typing import Any, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_INT_RE = re.compile(r"^-?\d+$")
_MAX_SELF_SERVE_EMPLOYEES = 100_000


def _parse_strict_employee_count(value: Any, field_name: str) -> Optional[int]:
    """Parse employee count strictly as a positive whole integer (reject booleans/floats)."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a whole integer, not a boolean.")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{field_name} must be a whole integer.")
        parsed = int(value)
    elif isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        if not _INT_RE.fullmatch(stripped):
            raise ValueError(f"{field_name} must be a valid whole integer.")
        parsed = int(stripped)
    else:
        raise ValueError(f"{field_name} must be a valid whole integer.")

    if parsed < 1:
        raise ValueError(f"{field_name} must be at least 1.")
    if parsed > _MAX_SELF_SERVE_EMPLOYEES:
        raise ValueError(f"{field_name} cannot exceed {_MAX_SELF_SERVE_EMPLOYEES}.")
    return parsed


class CreateOrderPayload(BaseModel):
    """Payload to initiate a Razorpay payment order (all amounts calculated server-side)."""

    expected_amount_paise: Optional[int] = Field(
        default=None, strict=True, ge=100,
        description="Total reviewed by the buyer. Used only to detect a price change.",
    )
    plan_id: Optional[str] = Field(
        default=None,
        max_length=100,
        description="Subscription plan ID (e.g. starter, growth, enterprise)",
    )
    plan_code: Optional[str] = Field(
        default=None,
        max_length=100,
        description="Subscription plan code (e.g. starter_hr, business_hr, enterprise)",
    )
    plan_name: Optional[str] = Field(
        default=None,
        max_length=150,
        description="Informational display plan name (never trusted for pricing)",
    )
    employee_count: Optional[int] = Field(
        default=None,
        description="Requested employee seat count",
    )
    employees: Optional[int] = Field(
        default=None,
        description="Duplicate alias for employee_count",
    )
    billing_cycle: str = Field(
        default="monthly",
        description="Billing frequency: 'monthly' or 'yearly'",
    )
    organization_id: Optional[str] = Field(
        default=None,
        max_length=64,
        description="Optional organization UUID for cross-check against authenticated tenant",
    )
    checkout_reference: Optional[str] = Field(
        default=None,
        max_length=120,
        description="Optional client checkout reference for idempotency",
    )

    @field_validator("billing_cycle")
    @classmethod
    def validate_billing_cycle(cls, v: str) -> str:
        clean = (v or "").strip().lower()
        if clean not in {"monthly", "yearly", "annual"}:
            raise ValueError("billing_cycle must be either 'monthly' or 'yearly'")
        return "yearly" if clean == "annual" else clean

    @field_validator("plan_id", "plan_code", mode="before")
    @classmethod
    def normalize_plan_identifier(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        clean = str(v).strip().lower()
        return clean or None

    @field_validator("plan_name", "checkout_reference", mode="before")
    @classmethod
    def strip_optional_text(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        clean = str(v).strip()
        return clean or None

    @field_validator("organization_id", mode="before")
    @classmethod
    def validate_organization_id(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        clean = str(v).strip()
        if not clean:
            return None
        try:
            return str(uuid.UUID(clean))
        except ValueError as exc:
            raise ValueError("organization_id must be a valid UUID.") from exc

    @field_validator("employee_count", mode="before")
    @classmethod
    def validate_employee_count(cls, v: Any) -> Optional[int]:
        return _parse_strict_employee_count(v, "employee_count")

    @field_validator("employees", mode="before")
    @classmethod
    def validate_employees(cls, v: Any) -> Optional[int]:
        return _parse_strict_employee_count(v, "employees")

    @model_validator(mode="after")
    def validate_plan_and_employee_consistency(self) -> "CreateOrderPayload":
        if not self.plan_id and not self.plan_code:
            raise ValueError("Either plan_id or plan_code is required.")
        if (
            self.employee_count is not None
            and self.employees is not None
            and self.employee_count != self.employees
        ):
            raise ValueError("Conflicting values provided for employee_count and employees.")
        return self

    @property
    def resolved_employee_count(self) -> Optional[int]:
        """Resolve unified employee count from employee_count / employees."""
        return self.employee_count if self.employee_count is not None else self.employees


class CreateOrderResponseData(BaseModel):
    """Response data for create order endpoint (contains NO secrets)."""

    payment_id: str = Field(..., description="Internal payment transaction ID")
    transaction_id: str = Field(..., description="Internal payment transaction ID alias")
    order_id: str = Field(..., description="Razorpay order ID (order_xxxxx)")
    razorpay_order_id: str = Field(..., description="Razorpay order ID alias")
    amount: int = Field(..., description="Authoritative payable amount in paise")
    amount_paise: int = Field(..., description="Authoritative payable amount in paise")
    base_amount: float = Field(..., description="Server-calculated base amount in INR before discount and tax")
    subtotal: float = Field(..., description="Server-calculated taxable subtotal in INR")
    discount_amount: float = Field(0.0, description="Server-calculated discount amount in INR")
    tax_amount: float = Field(0.0, description="Server-calculated tax (GST) amount in INR")
    gst_amount: float = Field(0.0, description="Server-calculated GST amount alias in INR")
    final_amount: float = Field(..., description="Server-calculated total payable amount in INR")
    total_amount: float = Field(..., description="Server-calculated total payable amount alias in INR")
    currency: str = Field("INR", description="Three-letter ISO currency code")
    key_id: str = Field(..., description="Public Razorpay Key ID for client checkout")
    razorpay_key_id: str = Field(..., description="Public Razorpay Key ID alias")
    plan_id: str = Field(..., description="Canonical plan identifier")
    plan_code: str = Field(..., description="Canonical plan code")
    plan_name: str = Field(..., description="Human readable plan name")
    employee_count: int = Field(..., description="Validated employee seat count")
    billing_cycle: str = Field(..., description="Billing cycle: monthly or yearly")
    receipt: str = Field(..., description="Unique order receipt reference")
    checkout_reference: str = Field(..., description="Checkout / idempotency reference")
    status: str = Field("CREATED", description="Payment order status")
    created_at: str = Field(..., description="ISO-8601 order creation timestamp")

    model_config = ConfigDict(populate_by_name=True)


class VerifyPaymentPayload(BaseModel):
    """Payload to verify a completed Razorpay payment."""

    razorpay_order_id: str = Field(..., min_length=5, description="Razorpay order ID")
    razorpay_payment_id: str = Field(..., min_length=5, description="Razorpay payment ID (pay_xxxxx)")
    razorpay_signature: str = Field(..., min_length=10, description="Razorpay HMAC SHA256 signature")

    @model_validator(mode="before")
    @classmethod
    def normalize_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            normalized = dict(data)
            if not normalized.get("razorpay_order_id") and normalized.get("order_id"):
                normalized["razorpay_order_id"] = normalized["order_id"]
            if not normalized.get("razorpay_payment_id") and normalized.get("payment_id"):
                normalized["razorpay_payment_id"] = normalized["payment_id"]
            if not normalized.get("razorpay_signature") and normalized.get("signature"):
                normalized["razorpay_signature"] = normalized["signature"]
            return normalized
        return data

    @field_validator("razorpay_order_id", "razorpay_payment_id", "razorpay_signature")
    @classmethod
    def strip_whitespace(cls, v: str) -> str:
        clean = (v or "").strip()
        if not clean:
            raise ValueError("Field cannot be empty or whitespace.")
        return clean


class PlanDetail(BaseModel):
    """Subscription plan details loaded from database pricing configuration."""

    plan_id: str
    plan_code: str
    name: str
    description: str
    currency: str = "INR"
    base_monthly_price: float
    monthly_price: float
    yearly_price: float
    included_employees: int
    seats: int
    per_employee_monthly_price: float
    per_employee_rate: float
    yearly_discount_percent: float = 0.0
    tax_rate_percent: float = 18.0
    min_employees: int = 1
    max_employees: Optional[int] = None
    is_active: bool = True
    is_popular: bool = False
    is_custom: bool = False
    features: List[str] = Field(default_factory=list)


class PaymentTransactionResponseData(BaseModel):
    """Safe representation of a payment transaction."""

    id: str
    company_id: str
    user_id: Optional[str] = None
    plan_id: str
    plan_code: Optional[str] = None
    plan_name: Optional[str] = None
    checkout_reference: Optional[str] = None
    receipt: Optional[str] = None
    employee_count: Optional[int] = None
    billing_cycle: str
    razorpay_order_id: str
    razorpay_payment_id: Optional[str] = None
    base_amount: Optional[float] = None
    discount_amount: float = 0.0
    tax_amount: float = 0.0
    total_amount: Optional[float] = None
    amount: float
    amount_paise: Optional[int] = None
    currency: str = "INR"
    status: str
    payment_method: Optional[str] = None
    failure_reason: Optional[str] = None
    created_at: str
    updated_at: str

    model_config = ConfigDict(populate_by_name=True, from_attributes=True)


class PaymentHistoryPaginationData(BaseModel):
    """Paginated payment transaction list."""

    items: List[PaymentTransactionResponseData]
    page: int = 1
    page_size: int = 20
    total: int = 0
    pages: int = 1
