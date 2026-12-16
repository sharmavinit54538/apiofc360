"""Typed Pydantic request and response schemas for OFC360 SaaS Billing APIs."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.payment_schemas import _parse_strict_employee_count


class CheckoutQuoteRequest(BaseModel):
    plan_id: Optional[str] = Field(default=None, max_length=100)
    plan_code: Optional[str] = Field(default=None, max_length=100)
    billing_cycle: str = Field(default="monthly")
    employee_count: Optional[int] = Field(default=None)
    coupon_code: Optional[str] = Field(default=None, max_length=64)
    apply_proration: bool = Field(default=False)

    @field_validator("billing_cycle")
    @classmethod
    def _norm_cycle(cls, v: str) -> str:
        c = (v or "monthly").strip().lower()
        if c == "annual":
            c = "yearly"
        if c not in {"monthly", "yearly"}:
            raise ValueError("billing_cycle must be 'monthly' or 'yearly'.")
        return c

    @field_validator("employee_count", mode="before")
    @classmethod
    def _val_emp(cls, v: Any) -> Optional[int]:
        return _parse_strict_employee_count(v, "employee_count")

    @model_validator(mode="after")
    def _need_plan(self) -> "CheckoutQuoteRequest":
        if not self.plan_id and not self.plan_code:
            raise ValueError("Either plan_id or plan_code is required.")
        return self


class CheckoutOrderRequest(CheckoutQuoteRequest):
    expected_amount_paise: Optional[int] = Field(default=None, strict=True, ge=100)
    checkout_reference: Optional[str] = Field(default=None, max_length=120)
    organization_id: Optional[str] = Field(default=None, max_length=64)

    @field_validator("organization_id", mode="before")
    @classmethod
    def _val_org(cls, v: Any) -> Optional[str]:
        if v is None or not str(v).strip():
            return None
        return str(uuid.UUID(str(v).strip()))


class VerifyOrderPaymentRequest(BaseModel):
    razorpay_order_id: str = Field(..., min_length=5, max_length=100)
    razorpay_payment_id: str = Field(..., min_length=5, max_length=100)
    razorpay_signature: str = Field(..., min_length=10, max_length=255)
    auto_capture: bool = Field(default=False)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            d = dict(data)
            d.setdefault("razorpay_order_id", d.get("order_id"))
            d.setdefault("razorpay_payment_id", d.get("payment_id"))
            d.setdefault("razorpay_signature", d.get("signature"))
            return d
        return data


class CreateRecurringSubscriptionRequest(BaseModel):
    plan_id: Optional[str] = Field(default=None, max_length=100)
    plan_code: Optional[str] = Field(default=None, max_length=100)
    billing_cycle: str = Field(default="monthly")
    employee_count: Optional[int] = Field(default=None)
    total_count: Optional[int] = Field(default=None, ge=1, le=240)

    @field_validator("employee_count", mode="before")
    @classmethod
    def _val_emp(cls, v: Any) -> Optional[int]:
        return _parse_strict_employee_count(v, "employee_count")


class VerifySubscriptionPaymentRequest(BaseModel):
    razorpay_payment_id: str = Field(..., min_length=5, max_length=100)
    razorpay_subscription_id: str = Field(..., min_length=5, max_length=100)
    razorpay_signature: str = Field(..., min_length=10, max_length=255)


class StartTrialRequest(BaseModel):
    plan_code: Optional[str] = Field(default="starter_hr", max_length=100)


class ChangePlanRequest(BaseModel):
    target_plan_code: str = Field(..., min_length=2, max_length=100)
    billing_cycle: str = Field(default="monthly")
    employee_count: Optional[int] = Field(default=None)

    @field_validator("employee_count", mode="before")
    @classmethod
    def _val_emp(cls, v: Any) -> Optional[int]:
        return _parse_strict_employee_count(v, "employee_count")


class CancelSubscriptionRequest(BaseModel):
    immediate: bool = Field(default=False)
    reason: Optional[str] = Field(default=None, max_length=500)


class CouponValidateRequest(BaseModel):
    coupon_code: str = Field(..., min_length=2, max_length=64)
    plan_id: Optional[str] = Field(default=None, max_length=100)
    plan_code: Optional[str] = Field(default=None, max_length=100)
    billing_cycle: str = Field(default="monthly")
    employee_count: Optional[int] = Field(default=None)


class BillingProfileUpdateRequest(BaseModel):
    legal_name: Optional[str] = Field(default=None, min_length=2, max_length=200)
    billing_email: Optional[str] = Field(default=None, max_length=255)
    billing_contact_name: Optional[str] = Field(default=None, max_length=150)
    billing_phone: Optional[str] = Field(default=None, max_length=32)
    address_line1: Optional[str] = Field(default=None, max_length=255)
    address_line2: Optional[str] = Field(default=None, max_length=255)
    city: Optional[str] = Field(default=None, max_length=100)
    state: Optional[str] = Field(default=None, max_length=100)
    state_code: Optional[str] = Field(default=None, max_length=4)
    postal_code: Optional[str] = Field(default=None, max_length=20)
    country: Optional[str] = Field(default=None, max_length=4)
    gstin: Optional[str] = Field(default=None, max_length=20)
    place_of_supply_state_code: Optional[str] = Field(default=None, max_length=4)
    tax_exempt: Optional[bool] = Field(default=None)

    model_config = ConfigDict(extra="forbid")

    @field_validator("billing_email")
    @classmethod
    def _val_email(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        clean = v.strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", clean):
            raise ValueError("Invalid billing_email address.")
        return clean


class TenantRefundRequest(BaseModel):
    payment_id: uuid.UUID
    amount_paise: Optional[int] = Field(default=None, strict=True, gt=0)
    reason: str = Field(..., min_length=3, max_length=500)
    idempotency_key: Optional[str] = Field(default=None, max_length=120)


class SuperAdminRefundRequest(BaseModel):
    payment_id: uuid.UUID
    amount_paise: Optional[int] = Field(default=None, strict=True, gt=0)
    reason: str = Field(..., min_length=3, max_length=500)
    speed: str = Field(default="normal")
    apply_entitlement_action: str = Field(default="none")
    idempotency_key: Optional[str] = Field(default=None, max_length=120)

    @field_validator("speed")
    @classmethod
    def _val_speed(cls, v: str) -> str:
        s = (v or "normal").strip().lower()
        if s not in {"normal", "optimum"}:
            raise ValueError("speed must be 'normal' or 'optimum'.")
        return s

    @field_validator("apply_entitlement_action")
    @classmethod
    def _val_action(cls, v: str) -> str:
        a = (v or "none").strip().lower()
        if a not in {"none", "downgrade", "cancel_immediately"}:
            raise ValueError("apply_entitlement_action must be 'none', 'downgrade', or 'cancel_immediately'.")
        return a


class SuperAdminReconcileRequest(BaseModel):
    lookback_hours: int = Field(default=48, ge=1, le=720)


class SuperAdminPolicyUpdateRequest(BaseModel):
    trial_days: Optional[int] = Field(default=None, ge=0, le=365)
    grace_period_days: Optional[int] = Field(default=None, ge=0, le=90)
    checkout_session_ttl_minutes: Optional[int] = Field(default=None, ge=5, le=1440)
    allow_self_serve_downgrade: Optional[bool] = None
    downgrade_timing: Optional[str] = None
    upgrade_proration_enabled: Optional[bool] = None
    recurring_subscriptions_enabled: Optional[bool] = None
    free_plan_enabled: Optional[bool] = None
    expired_access_mode: Optional[str] = None
    supplier_legal_name: Optional[str] = None
    supplier_gstin: Optional[str] = None
    supplier_state_code: Optional[str] = None
    supplier_state_name: Optional[str] = None
    supplier_address: Optional[str] = None
    supplier_email: Optional[str] = None
    default_sac_code: Optional[str] = None
    gst_enabled: Optional[bool] = None
    invoice_terms: Optional[str] = None
    refund_policy_notes: Optional[str] = None


class SuperAdminCouponCreateRequest(BaseModel):
    code: str = Field(..., min_length=2, max_length=64)
    description: Optional[str] = Field(default=None, max_length=255)
    discount_type: str = Field(default="percentage")
    discount_percent: Optional[float] = Field(default=None, ge=0, le=100)
    discount_amount_paise: Optional[int] = Field(default=None, ge=100)
    max_discount_paise: Optional[int] = Field(default=None, ge=100)
    min_order_paise: Optional[int] = Field(default=None, ge=100)
    applicable_plan_codes: List[str] = Field(default_factory=list)
    applicable_cycles: List[str] = Field(default_factory=list)
    max_redemptions: Optional[int] = Field(default=None, ge=1)
    max_redemptions_per_company: int = Field(default=1, ge=1, le=100)
    is_active: bool = True
