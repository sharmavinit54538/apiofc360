"""Normalized multi-tenant SaaS billing, Razorpay gateway, GST invoicing, and entitlement models."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin


class BillingSubscriptionStatus(str, Enum):
    FREE = "FREE"
    TRIALING = "TRIALING"
    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    PAST_DUE = "PAST_DUE"
    GRACE_PERIOD = "GRACE_PERIOD"
    PAUSED = "PAUSED"
    HALTED = "HALTED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class BillingPaymentStatus(str, Enum):
    CREATED = "CREATED"
    AUTHORIZED = "AUTHORIZED"
    CAPTURED = "CAPTURED"
    FAILED = "FAILED"
    PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED"
    REFUNDED = "REFUNDED"


class CheckoutSessionStatus(str, Enum):
    OPEN = "OPEN"
    ORDER_CREATED = "ORDER_CREATED"
    SUBSCRIPTION_CREATED = "SUBSCRIPTION_CREATED"
    PENDING_VERIFICATION = "PENDING_VERIFICATION"
    COMPLETED = "COMPLETED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class RefundStatus(str, Enum):
    REQUESTED = "REQUESTED"
    APPROVED = "APPROVED"
    PENDING = "PENDING"
    PROCESSED = "PROCESSED"
    FAILED = "FAILED"
    REJECTED = "REJECTED"


class WebhookEventStatus(str, Enum):
    RECEIVED = "RECEIVED"
    PROCESSING = "PROCESSING"
    PROCESSED = "PROCESSED"
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    DEAD_LETTER = "DEAD_LETTER"
    IGNORED = "IGNORED"


class BillingPlatformPolicy(TimestampMixin, Base):
    """Configurable platform-wide billing, trial, grace period, and Indian GST supplier settings."""

    __tablename__ = "billing_platform_policies"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    policy_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, default="default")
    trial_days: Mapped[int] = mapped_column(Integer, nullable=False, default=14, server_default=text("14"))
    grace_period_days: Mapped[int] = mapped_column(Integer, nullable=False, default=7, server_default=text("7"))
    checkout_session_ttl_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=30, server_default=text("30"))
    allow_self_serve_downgrade: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    downgrade_timing: Mapped[str] = mapped_column(String(32), nullable=False, default="end_of_cycle", server_default=text("'end_of_cycle'"))
    upgrade_proration_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    recurring_subscriptions_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    free_plan_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    expired_access_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="billing_and_read_only", server_default=text("'billing_and_read_only'"))
    supplier_legal_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    supplier_gstin: Mapped[str | None] = mapped_column(String(20), nullable=True)
    supplier_state_code: Mapped[str | None] = mapped_column(String(4), nullable=True)
    supplier_state_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    supplier_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    supplier_email: Mapped[str | None] = mapped_column(String(200), nullable=True)
    default_sac_code: Mapped[str] = mapped_column(String(16), nullable=False, default="998314", server_default=text("'998314'"))
    gst_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    invoice_terms: Mapped[str | None] = mapped_column(Text, nullable=True)
    refund_policy_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class BillingPlan(TimestampMixin, Base):
    """Canonical SaaS subscription plan definitions (synced with subscription_plans)."""

    __tablename__ = "billing_plans"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    legacy_plan_id: Mapped[str] = mapped_column(String(100), nullable=False, unique=True, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=False, unique=True, index=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    plan_type: Mapped[str] = mapped_column(String(32), nullable=False, default="standard", server_default=text("'standard'"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    is_popular: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    is_custom: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    is_trial_eligible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    trial_days: Mapped[int] = mapped_column(Integer, nullable=False, default=14, server_default=text("14"))
    included_employees: Mapped[int] = mapped_column(Integer, nullable=False, default=50, server_default=text("50"))
    min_employees: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    max_employees: Mapped[int | None] = mapped_column(Integer, nullable=True)
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    entitlements_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict, server_default=text("'{}'"))
    features_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default=text("'[]'"))
    metadata_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    is_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))

    prices: Mapped[list[BillingPlanPrice]] = relationship("BillingPlanPrice", back_populates="plan", lazy="selectin")


class BillingPlanPrice(TimestampMixin, Base):
    """Mode- and cycle-specific pricing schedules in integer minor units (paise)."""

    __tablename__ = "billing_plan_prices"
    __table_args__ = (
        Index("ix_billing_plan_prices_lookup", "plan_id", "gateway_mode", "billing_cycle", "is_active"),
        Index(
            "uq_billing_plan_prices_rzp_plan",
            "gateway_mode",
            "razorpay_plan_id",
            unique=True,
            postgresql_where=text("razorpay_plan_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    plan_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_plans.id", ondelete="CASCADE"), nullable=False, index=True)
    gateway_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="all", server_default=text("'all'"))
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR", server_default=text("'INR'"))
    billing_cycle: Mapped[str] = mapped_column(String(24), nullable=False)  # monthly | yearly
    base_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    per_employee_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    yearly_discount_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=Decimal("0.00"), server_default=text("0.00"))
    tax_rate_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=Decimal("18.00"), server_default=text("18.00"))
    razorpay_plan_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    effective_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))

    plan: Mapped[BillingPlan] = relationship("BillingPlan", back_populates="prices", lazy="select")


class BillingCustomer(TimestampMixin, Base):
    """Organization billing profile, GST details, and Razorpay customer mapping (isolated by mode)."""

    __tablename__ = "billing_customers"
    __table_args__ = (
        UniqueConstraint("company_id", "gateway_mode", name="uq_billing_customers_company_mode"),
        Index(
            "uq_billing_customers_rzp_id",
            "gateway_mode",
            "razorpay_customer_id",
            unique=True,
            postgresql_where=text("razorpay_customer_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    gateway_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="test", server_default=text("'test'"))
    razorpay_customer_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    legal_name: Mapped[str] = mapped_column(String(200), nullable=False)
    billing_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    billing_contact_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    billing_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    address_line1: Mapped[str | None] = mapped_column(String(255), nullable=True)
    address_line2: Mapped[str | None] = mapped_column(String(255), nullable=True)
    city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    state: Mapped[str | None] = mapped_column(String(100), nullable=True)
    state_code: Mapped[str | None] = mapped_column(String(4), nullable=True)
    postal_code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    country: Mapped[str] = mapped_column(String(4), nullable=False, default="IN", server_default=text("'IN'"))
    gstin: Mapped[str | None] = mapped_column(String(20), nullable=True)
    place_of_supply_state_code: Mapped[str | None] = mapped_column(String(4), nullable=True)
    tax_exempt: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    metadata_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class BillingCoupon(TimestampMixin, Base):
    """Database-backed promotional and discount coupons."""

    __tablename__ = "billing_coupons"
    __table_args__ = (
        CheckConstraint("discount_type IN ('percentage', 'fixed_paise')", name="ck_billing_coupons_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    code: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    discount_type: Mapped[str] = mapped_column(String(24), nullable=False, default="percentage")
    discount_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    discount_amount_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    max_discount_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    min_order_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR", server_default=text("'INR'"))
    applicable_plan_codes: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default=text("'[]'"))
    applicable_cycles: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default=text("'[]'"))
    max_redemptions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_redemptions_per_company: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    redemption_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    is_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))


class BillingCheckoutSession(TimestampMixin, Base):
    """Authoritative checkout session with immutable pricing & GST snapshot."""

    __tablename__ = "billing_checkout_sessions"
    __table_args__ = (
        UniqueConstraint("company_id", "checkout_reference", name="uq_billing_checkout_company_ref"),
        Index(
            "uq_billing_checkout_company_idem",
            "company_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("ix_billing_checkout_company_status", "company_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    plan_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_plans.id", ondelete="RESTRICT"), nullable=False)
    plan_price_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_plan_prices.id", ondelete="SET NULL"), nullable=True)
    coupon_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_coupons.id", ondelete="SET NULL"), nullable=True)
    gateway_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="test")
    checkout_mode: Mapped[str] = mapped_column(String(24), nullable=False, default="order")  # order | subscription
    checkout_reference: Mapped[str] = mapped_column(String(120), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    billing_cycle: Mapped[str] = mapped_column(String(24), nullable=False)
    employee_count: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    base_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    discount_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    coupon_discount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    taxable_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cgst_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    sgst_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    igst_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    tax_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    total_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    pricing_snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    tax_snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=CheckoutSessionStatus.OPEN.value, index=True)
    razorpay_order_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    razorpay_subscription_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class BillingSubscription(TimestampMixin, Base):
    """Authoritative organization subscription lifecycle state machine."""

    __tablename__ = "billing_subscriptions"
    __table_args__ = (
        Index(
            "uq_billing_sub_active_company_mode",
            "company_id",
            "gateway_mode",
            unique=True,
            postgresql_where=text("status NOT IN ('CANCELLED', 'EXPIRED')"),
        ),
        Index(
            "uq_billing_sub_rzp_id",
            "razorpay_subscription_id",
            unique=True,
            postgresql_where=text("razorpay_subscription_id IS NOT NULL"),
        ),
        Index("ix_billing_subscriptions_status_expiry", "status", "current_period_end", "trial_ends_at", "grace_period_ends_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_customers.id", ondelete="SET NULL"), nullable=True)
    plan_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_plans.id", ondelete="RESTRICT"), nullable=False)
    plan_price_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_plan_prices.id", ondelete="SET NULL"), nullable=True)
    gateway_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="test")
    billing_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="one_time_order")  # one_time_order | razorpay_recurring | manual_trial | free
    razorpay_subscription_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=BillingSubscriptionStatus.TRIALING.value, index=True)
    billing_cycle: Mapped[str] = mapped_column(String(24), nullable=False, default="monthly")
    seat_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=50)
    included_employees: Mapped[int] = mapped_column(Integer, nullable=False, default=50)
    extra_employees: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    unit_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    mrr_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    arr_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    trial_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trial_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    current_period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_billing_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    grace_period_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pending_plan_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_plans.id", ondelete="SET NULL"), nullable=True)
    pending_billing_cycle: Mapped[str | None] = mapped_column(String(24), nullable=True)
    pending_seat_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    plan: Mapped[BillingPlan] = relationship("BillingPlan", foreign_keys=[plan_id], lazy="selectin")
    items: Mapped[list[BillingSubscriptionItem]] = relationship("BillingSubscriptionItem", back_populates="subscription", lazy="selectin")


class BillingSubscriptionItem(TimestampMixin, Base):
    """Line-item breakdown of a subscription (base plan + extra employee seats)."""

    __tablename__ = "billing_subscription_items"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    subscription_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_subscriptions.id", ondelete="CASCADE"), nullable=False, index=True)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    item_type: Mapped[str] = mapped_column(String(32), nullable=False)  # base_plan | extra_seats
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    unit_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    total_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    effective_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    subscription: Mapped[BillingSubscription] = relationship("BillingSubscription", back_populates="items", lazy="select")


class BillingSubscriptionEvent(Base):
    """Immutable subscription state transition & lifecycle event ledger."""

    __tablename__ = "billing_subscription_events"
    __table_args__ = (
        Index("ix_billing_sub_events_sub_created", "subscription_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    subscription_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_subscriptions.id", ondelete="CASCADE"), nullable=False, index=True)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="api")
    payload_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class BillingOrder(TimestampMixin, Base):
    """Razorpay order records with immutable pricing snapshots."""

    __tablename__ = "billing_orders"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    checkout_session_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_checkout_sessions.id", ondelete="SET NULL"), nullable=True, index=True)
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_subscriptions.id", ondelete="SET NULL"), nullable=True, index=True)
    gateway_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="test", index=True)
    razorpay_order_id: Mapped[str] = mapped_column(String(100), nullable=False, unique=True, index=True)
    receipt: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    amount_paid_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    amount_due_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="created", index=True)
    pricing_snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    provider_payload_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class BillingPayment(TimestampMixin, Base):
    """Authoritative payment ledger in integer minor units (paise)."""

    __tablename__ = "billing_payments"
    __table_args__ = (
        Index(
            "uq_billing_payments_rzp_payment_id",
            "razorpay_payment_id",
            unique=True,
            postgresql_where=text("razorpay_payment_id IS NOT NULL"),
        ),
        Index("ix_billing_payments_company_status", "company_id", "status", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    order_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_orders.id", ondelete="SET NULL"), nullable=True, index=True)
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_subscriptions.id", ondelete="SET NULL"), nullable=True, index=True)
    checkout_session_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_checkout_sessions.id", ondelete="SET NULL"), nullable=True, index=True)
    legacy_transaction_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("payment_transactions.id", ondelete="SET NULL"), nullable=True, index=True)
    gateway_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="test", index=True)
    razorpay_order_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    razorpay_payment_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    razorpay_subscription_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    razorpay_signature: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=BillingPaymentStatus.CREATED.value, index=True)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    refunded_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    fee_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    tax_on_fee_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    net_settlement_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    method: Mapped[str | None] = mapped_column(String(50), nullable=True)
    method_details_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    verified_via: Mapped[str | None] = mapped_column(String(32), nullable=True)
    provider_payload_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class BillingPaymentAttempt(Base):
    """Per-verification/webhook/reconcile attempt trace for payment diagnostics."""

    __tablename__ = "billing_payment_attempts"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    checkout_session_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_checkout_sessions.id", ondelete="SET NULL"), nullable=True, index=True)
    order_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_orders.id", ondelete="SET NULL"), nullable=True, index=True)
    payment_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_payments.id", ondelete="SET NULL"), nullable=True, index=True)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    error_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="verify_api")
    provider_payload_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class BillingInvoice(TimestampMixin, Base):
    """Indian GST tax invoices (one authoritative invoice per payment)."""

    __tablename__ = "billing_invoices"
    __table_args__ = (
        Index(
            "uq_billing_invoices_payment_id",
            "payment_id",
            unique=True,
            postgresql_where=text("payment_id IS NOT NULL"),
        ),
        Index(
            "uq_billing_invoices_rzp_invoice_id",
            "razorpay_invoice_id",
            unique=True,
            postgresql_where=text("razorpay_invoice_id IS NOT NULL"),
        ),
        Index("ix_billing_invoices_company_issued", "company_id", "issued_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_subscriptions.id", ondelete="SET NULL"), nullable=True, index=True)
    order_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_orders.id", ondelete="SET NULL"), nullable=True)
    payment_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_payments.id", ondelete="SET NULL"), nullable=True)
    gateway_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="test")
    invoice_number: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    razorpay_invoice_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    document_source: Mapped[str] = mapped_column(String(32), nullable=False, default="ofc360_tax_invoice")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="paid", index=True)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    subtotal_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    discount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    taxable_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cgst_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    sgst_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    igst_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    tax_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    total_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    amount_paid_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    sac_code: Mapped[str] = mapped_column(String(16), nullable=False, default="998314")
    tax_treatment: Mapped[str] = mapped_column(String(32), nullable=False, default="inter_state_igst")
    supplier_snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    customer_snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pdf_storage_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    items: Mapped[list[BillingInvoiceItem]] = relationship("BillingInvoiceItem", back_populates="invoice", lazy="selectin")


class BillingInvoiceItem(Base):
    """Tax invoice line items."""

    __tablename__ = "billing_invoice_items"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    invoice_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_invoices.id", ondelete="CASCADE"), nullable=False, index=True)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    sac_code: Mapped[str] = mapped_column(String(16), nullable=False, default="998314")
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    unit_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    discount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    taxable_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cgst_rate_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=Decimal("0.00"))
    sgst_rate_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=Decimal("0.00"))
    igst_rate_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=Decimal("0.00"))
    tax_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    total_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    invoice: Mapped[BillingInvoice] = relationship("BillingInvoice", back_populates="items", lazy="select")


class BillingRefund(TimestampMixin, Base):
    """Super Admin-controlled payment refund records with idempotency and balance checks."""

    __tablename__ = "billing_refunds"
    __table_args__ = (
        Index(
            "uq_billing_refunds_rzp_id",
            "razorpay_refund_id",
            unique=True,
            postgresql_where=text("razorpay_refund_id IS NOT NULL"),
        ),
        Index("ix_billing_refunds_company_status", "company_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    payment_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_payments.id", ondelete="RESTRICT"), nullable=False, index=True)
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_invoices.id", ondelete="SET NULL"), nullable=True)
    gateway_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="test")
    razorpay_refund_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    speed: Mapped[str] = mapped_column(String(16), nullable=False, default="normal")
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=RefundStatus.REQUESTED.value, index=True)
    requested_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    apply_entitlement_action: Mapped[str] = mapped_column(String(32), nullable=False, default="none")
    provider_payload_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class BillingCreditNote(TimestampMixin, Base):
    """GST credit notes linked to refunded invoices."""

    __tablename__ = "billing_credit_notes"
    __table_args__ = (
        Index(
            "uq_billing_credit_notes_refund_id",
            "refund_id",
            unique=True,
            postgresql_where=text("refund_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    invoice_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_invoices.id", ondelete="RESTRICT"), nullable=False, index=True)
    refund_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_refunds.id", ondelete="SET NULL"), nullable=True)
    credit_note_number: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    taxable_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cgst_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    sgst_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    igst_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    tax_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    total_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="issued")
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class BillingDispute(TimestampMixin, Base):
    """Chargeback and Razorpay payment dispute tracking."""

    __tablename__ = "billing_disputes"
    __table_args__ = (
        Index(
            "uq_billing_disputes_rzp_id",
            "razorpay_dispute_id",
            unique=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    payment_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_payments.id", ondelete="SET NULL"), nullable=True, index=True)
    gateway_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="test")
    razorpay_dispute_id: Mapped[str] = mapped_column(String(100), nullable=False)
    razorpay_payment_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    reason_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    phase: Mapped[str | None] = mapped_column(String(50), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open", index=True)
    respond_by: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provider_payload_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class BillingWebhookEvent(TimestampMixin, Base):
    """Durable, deduplicated Razorpay webhook ingestion, retry, and dead-letter store."""

    __tablename__ = "billing_webhook_events"
    __table_args__ = (
        Index(
            "uq_billing_webhook_provider_event_id",
            "provider",
            "event_id",
            unique=True,
            postgresql_where=text("event_id IS NOT NULL"),
        ),
        Index("ix_billing_webhook_status_retry", "status", "next_retry_at"),
        Index("ix_billing_webhook_payload_hash", "payload_hash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="SET NULL"), nullable=True, index=True)
    gateway_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="test")
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="razorpay")
    event_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    razorpay_order_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    razorpay_payment_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    razorpay_subscription_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    razorpay_refund_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    signature_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    raw_headers_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    raw_payload_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=WebhookEventStatus.RECEIVED.value, index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    processing_log_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default=text("'[]'"))


class BillingCouponRedemption(TimestampMixin, Base):
    """Per-company coupon redemption ledger."""

    __tablename__ = "billing_coupon_redemptions"
    __table_args__ = (
        Index(
            "uq_billing_coupon_redemption_session",
            "coupon_id",
            "checkout_session_id",
            unique=True,
            postgresql_where=text("checkout_session_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    coupon_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_coupons.id", ondelete="RESTRICT"), nullable=False, index=True)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    checkout_session_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_checkout_sessions.id", ondelete="SET NULL"), nullable=True)
    payment_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_payments.id", ondelete="SET NULL"), nullable=True)
    discount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="reserved")  # reserved | redeemed | released
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BillingEntitlement(TimestampMixin, Base):
    """Active computed entitlement limits and enabled modules per organization."""

    __tablename__ = "billing_entitlements"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("billing_subscriptions.id", ondelete="SET NULL"), nullable=True)
    plan_code: Mapped[str] = mapped_column(String(100), nullable=False, default="trial")
    max_employees: Mapped[int] = mapped_column(Integer, nullable=False, default=50)
    enabled_modules: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict, server_default=text("'{}'"))
    max_active_jobs: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_ai_requests_monthly: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_storage_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    limits_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict, server_default=text("'{}'"))
    read_only_mode: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    effective_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="subscription")


class BillingUsage(TimestampMixin, Base):
    """Monthly metered usage snapshots per organization."""

    __tablename__ = "billing_usage"
    __table_args__ = (
        UniqueConstraint("company_id", "period_key", name="uq_billing_usage_company_period"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    period_key: Mapped[str] = mapped_column(String(16), nullable=False)  # YYYY-MM
    active_employees_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_jobs_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ai_requests_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ai_jd_generations_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    ai_interviews_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    ai_hr_messages_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    api_requests_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    storage_used_mb: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class BillingIdempotencyKey(TimestampMixin, Base):
    """Database-level idempotency registry for mutating billing operations."""

    __tablename__ = "billing_idempotency_keys"
    __table_args__ = (
        UniqueConstraint("company_id", "scope", "idempotency_key", name="uq_billing_idempotency_scope_key", postgresql_nulls_not_distinct=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True, index=True)
    scope: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="IN_PROGRESS")
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_body_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class BillingReconciliationRun(Base):
    """Scheduled and manual Razorpay <-> PostgreSQL reconciliation execution records."""

    __tablename__ = "billing_reconciliation_runs"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    gateway_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="test")
    trigger_source: Mapped[str] = mapped_column(String(32), nullable=False, default="scheduled")
    triggered_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(String(36), nullable=False, default="RUNNING")
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    orders_checked: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    payments_checked: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    subscriptions_checked: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    refunds_checked: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    auto_recovered_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    discrepancies_found: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    discrepancies_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    summary_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BillingAuditLog(Base):
    """Immutable financial audit trail for all billing mutations."""

    __tablename__ = "billing_audit_logs"
    __table_args__ = (
        Index("ix_billing_audit_company_created", "company_id", "created_at"),
        Index("ix_billing_audit_resource", "resource_type", "resource_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="SET NULL"), nullable=True, index=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_role: Mapped[str | None] = mapped_column(String(50), nullable=True)
    actor_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    action: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    gateway_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    before_state_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after_state_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class BillingNotificationLog(TimestampMixin, Base):
    """Idempotent billing email delivery tracking and retry log."""

    __tablename__ = "billing_notification_logs"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_billing_notif_dedupe_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    recipient_email: Mapped[str] = mapped_column(String(255), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(180), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING")  # PENDING | SENT | FAILED
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
