"""Add normalized billing tables, GST invoicing, webhooks, refunds, entitlements, and audit logs.

Revision ID: 20261215160000
Revises: 20261211120000
Create Date: 2026-12-15 16:00:00.000000
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import json
import sys
from pathlib import Path
from typing import Sequence, Union
import uuid

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

_ALEMBIC_DIR = str(Path(__file__).resolve().parents[1])
if _ALEMBIC_DIR not in sys.path:
    sys.path.insert(0, _ALEMBIC_DIR)

from helpers import (  # noqa: E402
    get_bind,
    safe_alter_column_type,
    safe_create_index,
    safe_create_table,
    safe_drop_table,
    table_exists,
)

revision: str = "20261215160000"
down_revision: Union[str, None] = "20261211120000"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _paise(val: object) -> int:
    if val is None:
        return 0
    return int((Decimal(str(val)) * Decimal("100")).to_integral_value(rounding=ROUND_HALF_UP))


def upgrade() -> None:
    bind = get_bind()

    # Widen payment_transactions.amount_paise to BigInteger without touching existing data
    if table_exists("payment_transactions", bind=bind):
        safe_alter_column_type(
            "payment_transactions",
            "amount_paise",
            sa.BigInteger(),
            existing_type=sa.Integer(),
            existing_nullable=False,
        )

    # 1. billing_platform_policies
    safe_create_table(
        "billing_platform_policies",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("policy_key", sa.String(length=64), nullable=False, unique=True),
            sa.Column("trial_days", sa.Integer(), nullable=False, server_default=sa.text("14")),
            sa.Column("grace_period_days", sa.Integer(), nullable=False, server_default=sa.text("7")),
            sa.Column("checkout_session_ttl_minutes", sa.Integer(), nullable=False, server_default=sa.text("30")),
            sa.Column("allow_self_serve_downgrade", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("downgrade_timing", sa.String(length=32), nullable=False, server_default=sa.text("'end_of_cycle'")),
            sa.Column("upgrade_proration_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("recurring_subscriptions_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("free_plan_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("expired_access_mode", sa.String(length=32), nullable=False, server_default=sa.text("'billing_and_read_only'")),
            sa.Column("supplier_legal_name", sa.String(length=200), nullable=True),
            sa.Column("supplier_gstin", sa.String(length=20), nullable=True),
            sa.Column("supplier_state_code", sa.String(length=4), nullable=True),
            sa.Column("supplier_state_name", sa.String(length=80), nullable=True),
            sa.Column("supplier_address", sa.Text(), nullable=True),
            sa.Column("supplier_email", sa.String(length=200), nullable=True),
            sa.Column("default_sac_code", sa.String(length=16), nullable=False, server_default=sa.text("'998314'")),
            sa.Column("gst_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("invoice_terms", sa.Text(), nullable=True),
            sa.Column("refund_policy_notes", sa.Text(), nullable=True),
            sa.Column("metadata_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )

    # 2. billing_plans
    safe_create_table(
        "billing_plans",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("legacy_plan_id", sa.String(length=100), nullable=False),
            sa.Column("code", sa.String(length=100), nullable=False),
            sa.Column("name", sa.String(length=150), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("plan_type", sa.String(length=32), nullable=False, server_default=sa.text("'standard'")),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("is_popular", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("is_custom", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("is_trial_eligible", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("trial_days", sa.Integer(), nullable=False, server_default=sa.text("14")),
            sa.Column("included_employees", sa.Integer(), nullable=False, server_default=sa.text("50")),
            sa.Column("min_employees", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("max_employees", sa.Integer(), nullable=True),
            sa.Column("display_order", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("entitlements_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("features_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("metadata_json", sa.JSON(), nullable=True),
            sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_plans_legacy_plan_id", "billing_plans", ["legacy_plan_id"], unique=True)
    safe_create_index("ix_billing_plans_code", "billing_plans", ["code"], unique=True)

    # 3. billing_plan_prices
    safe_create_table(
        "billing_plan_prices",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("plan_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_plans.id", ondelete="CASCADE"), nullable=False),
            sa.Column("gateway_mode", sa.String(length=16), nullable=False, server_default=sa.text("'all'")),
            sa.Column("currency", sa.String(length=10), nullable=False, server_default=sa.text("'INR'")),
            sa.Column("billing_cycle", sa.String(length=24), nullable=False),
            sa.Column("base_amount_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("per_employee_amount_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("yearly_discount_percent", sa.Numeric(5, 2), nullable=False, server_default=sa.text("0.00")),
            sa.Column("tax_rate_percent", sa.Numeric(5, 2), nullable=False, server_default=sa.text("18.00")),
            sa.Column("razorpay_plan_id", sa.String(length=100), nullable=True),
            sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("effective_to", sa.DateTime(timezone=True), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_plan_prices_plan_id", "billing_plan_prices", ["plan_id"])
    safe_create_index("ix_billing_plan_prices_lookup", "billing_plan_prices", ["plan_id", "gateway_mode", "billing_cycle", "is_active"])
    safe_create_index(
        "uq_billing_plan_prices_rzp_plan",
        "billing_plan_prices",
        ["gateway_mode", "razorpay_plan_id"],
        unique=True,
        postgresql_where="razorpay_plan_id IS NOT NULL",
    )

    # 4. billing_customers
    safe_create_table(
        "billing_customers",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("gateway_mode", sa.String(length=16), nullable=False, server_default=sa.text("'test'")),
            sa.Column("razorpay_customer_id", sa.String(length=100), nullable=True),
            sa.Column("legal_name", sa.String(length=200), nullable=False),
            sa.Column("billing_email", sa.String(length=255), nullable=True),
            sa.Column("billing_contact_name", sa.String(length=150), nullable=True),
            sa.Column("billing_phone", sa.String(length=32), nullable=True),
            sa.Column("address_line1", sa.String(length=255), nullable=True),
            sa.Column("address_line2", sa.String(length=255), nullable=True),
            sa.Column("city", sa.String(length=100), nullable=True),
            sa.Column("state", sa.String(length=100), nullable=True),
            sa.Column("state_code", sa.String(length=4), nullable=True),
            sa.Column("postal_code", sa.String(length=20), nullable=True),
            sa.Column("country", sa.String(length=4), nullable=False, server_default=sa.text("'IN'")),
            sa.Column("gstin", sa.String(length=20), nullable=True),
            sa.Column("place_of_supply_state_code", sa.String(length=4), nullable=True),
            sa.Column("tax_exempt", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("metadata_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("company_id", "gateway_mode", name="uq_billing_customers_company_mode"),
        ],
    )
    safe_create_index("ix_billing_customers_company_id", "billing_customers", ["company_id"])
    safe_create_index(
        "uq_billing_customers_rzp_id",
        "billing_customers",
        ["gateway_mode", "razorpay_customer_id"],
        unique=True,
        postgresql_where="razorpay_customer_id IS NOT NULL",
    )

    # 5. billing_coupons
    safe_create_table(
        "billing_coupons",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("code", sa.String(length=64), nullable=False),
            sa.Column("description", sa.String(length=255), nullable=True),
            sa.Column("discount_type", sa.String(length=24), nullable=False, server_default=sa.text("'percentage'")),
            sa.Column("discount_percent", sa.Numeric(5, 2), nullable=True),
            sa.Column("discount_amount_paise", sa.BigInteger(), nullable=True),
            sa.Column("max_discount_paise", sa.BigInteger(), nullable=True),
            sa.Column("min_order_paise", sa.BigInteger(), nullable=True),
            sa.Column("currency", sa.String(length=10), nullable=False, server_default=sa.text("'INR'")),
            sa.Column("applicable_plan_codes", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("applicable_cycles", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("max_redemptions", sa.Integer(), nullable=True),
            sa.Column("max_redemptions_per_company", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("redemption_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("valid_from", sa.DateTime(timezone=True), nullable=True),
            sa.Column("valid_until", sa.DateTime(timezone=True), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("discount_type IN ('percentage', 'fixed_paise')", name="ck_billing_coupons_type"),
        ],
    )
    safe_create_index("ix_billing_coupons_code", "billing_coupons", ["code"], unique=True)

    # 6. billing_checkout_sessions
    safe_create_table(
        "billing_checkout_sessions",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("plan_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_plans.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("plan_price_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_plan_prices.id", ondelete="SET NULL"), nullable=True),
            sa.Column("coupon_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_coupons.id", ondelete="SET NULL"), nullable=True),
            sa.Column("gateway_mode", sa.String(length=16), nullable=False),
            sa.Column("checkout_mode", sa.String(length=24), nullable=False),
            sa.Column("checkout_reference", sa.String(length=120), nullable=False),
            sa.Column("idempotency_key", sa.String(length=128), nullable=True),
            sa.Column("billing_cycle", sa.String(length=24), nullable=False),
            sa.Column("employee_count", sa.Integer(), nullable=False),
            sa.Column("currency", sa.String(length=10), nullable=False),
            sa.Column("base_amount_paise", sa.BigInteger(), nullable=False),
            sa.Column("discount_amount_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("coupon_discount_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("taxable_amount_paise", sa.BigInteger(), nullable=False),
            sa.Column("cgst_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("sgst_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("igst_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("tax_amount_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("total_amount_paise", sa.BigInteger(), nullable=False),
            sa.Column("pricing_snapshot_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("tax_snapshot_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'OPEN'")),
            sa.Column("razorpay_order_id", sa.String(length=100), nullable=True),
            sa.Column("razorpay_subscription_id", sa.String(length=100), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("failure_reason", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("company_id", "checkout_reference", name="uq_billing_checkout_company_ref"),
        ],
    )
    safe_create_index("ix_billing_checkout_sessions_company_id", "billing_checkout_sessions", ["company_id"])
    safe_create_index("ix_billing_checkout_company_status", "billing_checkout_sessions", ["company_id", "status"])
    safe_create_index("ix_billing_checkout_sessions_razorpay_order_id", "billing_checkout_sessions", ["razorpay_order_id"])
    safe_create_index("ix_billing_checkout_sessions_razorpay_subscription_id", "billing_checkout_sessions", ["razorpay_subscription_id"])
    safe_create_index(
        "uq_billing_checkout_company_idem",
        "billing_checkout_sessions",
        ["company_id", "idempotency_key"],
        unique=True,
        postgresql_where="idempotency_key IS NOT NULL",
    )

    # 7. billing_subscriptions
    safe_create_table(
        "billing_subscriptions",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("customer_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_customers.id", ondelete="SET NULL"), nullable=True),
            sa.Column("plan_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_plans.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("plan_price_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_plan_prices.id", ondelete="SET NULL"), nullable=True),
            sa.Column("gateway_mode", sa.String(length=16), nullable=False),
            sa.Column("billing_mode", sa.String(length=32), nullable=False),
            sa.Column("razorpay_subscription_id", sa.String(length=100), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("billing_cycle", sa.String(length=24), nullable=False),
            sa.Column("seat_limit", sa.Integer(), nullable=False, server_default=sa.text("50")),
            sa.Column("included_employees", sa.Integer(), nullable=False, server_default=sa.text("50")),
            sa.Column("extra_employees", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("currency", sa.String(length=10), nullable=False, server_default=sa.text("'INR'")),
            sa.Column("unit_amount_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("mrr_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("arr_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("trial_starts_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("trial_ends_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("current_period_start", sa.DateTime(timezone=True), nullable=True),
            sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
            sa.Column("next_billing_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("grace_period_ends_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancel_at_period_end", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancellation_reason", sa.Text(), nullable=True),
            sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("expired_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("pending_plan_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_plans.id", ondelete="SET NULL"), nullable=True),
            sa.Column("pending_billing_cycle", sa.String(length=24), nullable=True),
            sa.Column("pending_seat_limit", sa.Integer(), nullable=True),
            sa.Column("metadata_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_subscriptions_company_id", "billing_subscriptions", ["company_id"])
    safe_create_index("ix_billing_subscriptions_status", "billing_subscriptions", ["status"])
    safe_create_index("ix_billing_subscriptions_status_expiry", "billing_subscriptions", ["status", "current_period_end", "trial_ends_at", "grace_period_ends_at"])
    safe_create_index(
        "uq_billing_sub_active_company_mode",
        "billing_subscriptions",
        ["company_id", "gateway_mode"],
        unique=True,
        postgresql_where="status NOT IN ('CANCELLED', 'EXPIRED')",
    )
    safe_create_index(
        "uq_billing_sub_rzp_id",
        "billing_subscriptions",
        ["razorpay_subscription_id"],
        unique=True,
        postgresql_where="razorpay_subscription_id IS NOT NULL",
    )

    # 8. billing_subscription_items
    safe_create_table(
        "billing_subscription_items",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("subscription_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_subscriptions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("item_type", sa.String(length=32), nullable=False),
            sa.Column("description", sa.String(length=255), nullable=False),
            sa.Column("quantity", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("unit_amount_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("total_amount_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("currency", sa.String(length=10), nullable=False, server_default=sa.text("'INR'")),
            sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("effective_to", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_subscription_items_subscription_id", "billing_subscription_items", ["subscription_id"])
    safe_create_index("ix_billing_subscription_items_company_id", "billing_subscription_items", ["company_id"])

    # 9. billing_subscription_events
    safe_create_table(
        "billing_subscription_events",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("subscription_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_subscriptions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("event_type", sa.String(length=64), nullable=False),
            sa.Column("from_status", sa.String(length=32), nullable=True),
            sa.Column("to_status", sa.String(length=32), nullable=True),
            sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("source", sa.String(length=32), nullable=False, server_default=sa.text("'api'")),
            sa.Column("payload_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_subscription_events_subscription_id", "billing_subscription_events", ["subscription_id"])
    safe_create_index("ix_billing_subscription_events_company_id", "billing_subscription_events", ["company_id"])
    safe_create_index("ix_billing_sub_events_sub_created", "billing_subscription_events", ["subscription_id", "created_at"])

    # 10. billing_orders
    safe_create_table(
        "billing_orders",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("checkout_session_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_checkout_sessions.id", ondelete="SET NULL"), nullable=True),
            sa.Column("subscription_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_subscriptions.id", ondelete="SET NULL"), nullable=True),
            sa.Column("gateway_mode", sa.String(length=16), nullable=False),
            sa.Column("razorpay_order_id", sa.String(length=100), nullable=False),
            sa.Column("receipt", sa.String(length=64), nullable=False),
            sa.Column("amount_paise", sa.BigInteger(), nullable=False),
            sa.Column("amount_paid_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("amount_due_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("currency", sa.String(length=10), nullable=False, server_default=sa.text("'INR'")),
            sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'created'")),
            sa.Column("pricing_snapshot_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("provider_payload_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_orders_company_id", "billing_orders", ["company_id"])
    safe_create_index("ix_billing_orders_checkout_session_id", "billing_orders", ["checkout_session_id"])
    safe_create_index("ix_billing_orders_subscription_id", "billing_orders", ["subscription_id"])
    safe_create_index("ix_billing_orders_gateway_mode", "billing_orders", ["gateway_mode"])
    safe_create_index("ix_billing_orders_razorpay_order_id", "billing_orders", ["razorpay_order_id"], unique=True)
    safe_create_index("ix_billing_orders_receipt", "billing_orders", ["receipt"], unique=True)
    safe_create_index("ix_billing_orders_status", "billing_orders", ["status"])

    # 11. billing_payments
    safe_create_table(
        "billing_payments",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("order_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_orders.id", ondelete="SET NULL"), nullable=True),
            sa.Column("subscription_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_subscriptions.id", ondelete="SET NULL"), nullable=True),
            sa.Column("checkout_session_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_checkout_sessions.id", ondelete="SET NULL"), nullable=True),
            sa.Column("legacy_transaction_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("payment_transactions.id", ondelete="SET NULL"), nullable=True),
            sa.Column("gateway_mode", sa.String(length=16), nullable=False),
            sa.Column("razorpay_order_id", sa.String(length=100), nullable=True),
            sa.Column("razorpay_payment_id", sa.String(length=100), nullable=True),
            sa.Column("razorpay_subscription_id", sa.String(length=100), nullable=True),
            sa.Column("razorpay_signature", sa.String(length=255), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'CREATED'")),
            sa.Column("amount_paise", sa.BigInteger(), nullable=False),
            sa.Column("refunded_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("fee_paise", sa.BigInteger(), nullable=True),
            sa.Column("tax_on_fee_paise", sa.BigInteger(), nullable=True),
            sa.Column("net_settlement_paise", sa.BigInteger(), nullable=True),
            sa.Column("currency", sa.String(length=10), nullable=False, server_default=sa.text("'INR'")),
            sa.Column("method", sa.String(length=50), nullable=True),
            sa.Column("method_details_json", sa.JSON(), nullable=True),
            sa.Column("failure_code", sa.String(length=80), nullable=True),
            sa.Column("failure_reason", sa.Text(), nullable=True),
            sa.Column("authorized_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("captured_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("verified_via", sa.String(length=32), nullable=True),
            sa.Column("provider_payload_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_payments_company_id", "billing_payments", ["company_id"])
    safe_create_index("ix_billing_payments_order_id", "billing_payments", ["order_id"])
    safe_create_index("ix_billing_payments_subscription_id", "billing_payments", ["subscription_id"])
    safe_create_index("ix_billing_payments_checkout_session_id", "billing_payments", ["checkout_session_id"])
    safe_create_index("ix_billing_payments_legacy_transaction_id", "billing_payments", ["legacy_transaction_id"])
    safe_create_index("ix_billing_payments_gateway_mode", "billing_payments", ["gateway_mode"])
    safe_create_index("ix_billing_payments_razorpay_order_id", "billing_payments", ["razorpay_order_id"])
    safe_create_index("ix_billing_payments_razorpay_payment_id", "billing_payments", ["razorpay_payment_id"])
    safe_create_index("ix_billing_payments_razorpay_subscription_id", "billing_payments", ["razorpay_subscription_id"])
    safe_create_index("ix_billing_payments_status", "billing_payments", ["status"])
    safe_create_index("ix_billing_payments_company_status", "billing_payments", ["company_id", "status", "created_at"])
    safe_create_index(
        "uq_billing_payments_rzp_payment_id",
        "billing_payments",
        ["razorpay_payment_id"],
        unique=True,
        postgresql_where="razorpay_payment_id IS NOT NULL",
    )

    # 12. billing_payment_attempts
    safe_create_table(
        "billing_payment_attempts",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("checkout_session_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_checkout_sessions.id", ondelete="SET NULL"), nullable=True),
            sa.Column("order_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_orders.id", ondelete="SET NULL"), nullable=True),
            sa.Column("payment_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_payments.id", ondelete="SET NULL"), nullable=True),
            sa.Column("attempt_number", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("error_code", sa.String(length=80), nullable=True),
            sa.Column("error_description", sa.Text(), nullable=True),
            sa.Column("source", sa.String(length=32), nullable=False, server_default=sa.text("'verify_api'")),
            sa.Column("provider_payload_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_payment_attempts_company_id", "billing_payment_attempts", ["company_id"])
    safe_create_index("ix_billing_payment_attempts_checkout_session_id", "billing_payment_attempts", ["checkout_session_id"])
    safe_create_index("ix_billing_payment_attempts_order_id", "billing_payment_attempts", ["order_id"])
    safe_create_index("ix_billing_payment_attempts_payment_id", "billing_payment_attempts", ["payment_id"])

    # 13. billing_invoices
    safe_create_table(
        "billing_invoices",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("subscription_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_subscriptions.id", ondelete="SET NULL"), nullable=True),
            sa.Column("order_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_orders.id", ondelete="SET NULL"), nullable=True),
            sa.Column("payment_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_payments.id", ondelete="SET NULL"), nullable=True),
            sa.Column("gateway_mode", sa.String(length=16), nullable=False),
            sa.Column("invoice_number", sa.String(length=64), nullable=False),
            sa.Column("razorpay_invoice_id", sa.String(length=100), nullable=True),
            sa.Column("document_source", sa.String(length=32), nullable=False, server_default=sa.text("'ofc360_tax_invoice'")),
            sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'paid'")),
            sa.Column("currency", sa.String(length=10), nullable=False, server_default=sa.text("'INR'")),
            sa.Column("subtotal_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("discount_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("taxable_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("cgst_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("sgst_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("igst_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("tax_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("total_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("amount_paid_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("sac_code", sa.String(length=16), nullable=False, server_default=sa.text("'998314'")),
            sa.Column("tax_treatment", sa.String(length=32), nullable=False, server_default=sa.text("'inter_state_igst'")),
            sa.Column("supplier_snapshot_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("customer_snapshot_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("period_start", sa.DateTime(timezone=True), nullable=True),
            sa.Column("period_end", sa.DateTime(timezone=True), nullable=True),
            sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("pdf_storage_path", sa.String(length=500), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_invoices_company_id", "billing_invoices", ["company_id"])
    safe_create_index("ix_billing_invoices_subscription_id", "billing_invoices", ["subscription_id"])
    safe_create_index("ix_billing_invoices_invoice_number", "billing_invoices", ["invoice_number"], unique=True)
    safe_create_index("ix_billing_invoices_status", "billing_invoices", ["status"])
    safe_create_index("ix_billing_invoices_company_issued", "billing_invoices", ["company_id", "issued_at"])
    safe_create_index(
        "uq_billing_invoices_payment_id",
        "billing_invoices",
        ["payment_id"],
        unique=True,
        postgresql_where="payment_id IS NOT NULL",
    )
    safe_create_index(
        "uq_billing_invoices_rzp_invoice_id",
        "billing_invoices",
        ["razorpay_invoice_id"],
        unique=True,
        postgresql_where="razorpay_invoice_id IS NOT NULL",
    )

    # 14. billing_invoice_items
    safe_create_table(
        "billing_invoice_items",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("invoice_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_invoices.id", ondelete="CASCADE"), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("description", sa.String(length=255), nullable=False),
            sa.Column("sac_code", sa.String(length=16), nullable=False, server_default=sa.text("'998314'")),
            sa.Column("quantity", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("unit_amount_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("discount_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("taxable_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("cgst_rate_percent", sa.Numeric(5, 2), nullable=False, server_default=sa.text("0.00")),
            sa.Column("sgst_rate_percent", sa.Numeric(5, 2), nullable=False, server_default=sa.text("0.00")),
            sa.Column("igst_rate_percent", sa.Numeric(5, 2), nullable=False, server_default=sa.text("0.00")),
            sa.Column("tax_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("total_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default=sa.text("0")),
        ],
    )
    safe_create_index("ix_billing_invoice_items_invoice_id", "billing_invoice_items", ["invoice_id"])
    safe_create_index("ix_billing_invoice_items_company_id", "billing_invoice_items", ["company_id"])

    # 15. billing_refunds
    safe_create_table(
        "billing_refunds",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("payment_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_payments.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("invoice_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_invoices.id", ondelete="SET NULL"), nullable=True),
            sa.Column("gateway_mode", sa.String(length=16), nullable=False),
            sa.Column("razorpay_refund_id", sa.String(length=100), nullable=True),
            sa.Column("idempotency_key", sa.String(length=128), nullable=False, unique=True),
            sa.Column("amount_paise", sa.BigInteger(), nullable=False),
            sa.Column("currency", sa.String(length=10), nullable=False, server_default=sa.text("'INR'")),
            sa.Column("speed", sa.String(length=16), nullable=False, server_default=sa.text("'normal'")),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'REQUESTED'")),
            sa.Column("requested_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("approved_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("failure_reason", sa.Text(), nullable=True),
            sa.Column("apply_entitlement_action", sa.String(length=32), nullable=False, server_default=sa.text("'none'")),
            sa.Column("provider_payload_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_refunds_company_id", "billing_refunds", ["company_id"])
    safe_create_index("ix_billing_refunds_payment_id", "billing_refunds", ["payment_id"])
    safe_create_index("ix_billing_refunds_status", "billing_refunds", ["status"])
    safe_create_index("ix_billing_refunds_company_status", "billing_refunds", ["company_id", "status"])
    safe_create_index(
        "uq_billing_refunds_rzp_id",
        "billing_refunds",
        ["razorpay_refund_id"],
        unique=True,
        postgresql_where="razorpay_refund_id IS NOT NULL",
    )

    # 16. billing_credit_notes
    safe_create_table(
        "billing_credit_notes",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("invoice_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_invoices.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("refund_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_refunds.id", ondelete="SET NULL"), nullable=True),
            sa.Column("credit_note_number", sa.String(length=64), nullable=False, unique=True),
            sa.Column("currency", sa.String(length=10), nullable=False, server_default=sa.text("'INR'")),
            sa.Column("taxable_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("cgst_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("sgst_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("igst_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("tax_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("total_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False, server_default=sa.text("'issued'")),
            sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_credit_notes_company_id", "billing_credit_notes", ["company_id"])
    safe_create_index("ix_billing_credit_notes_invoice_id", "billing_credit_notes", ["invoice_id"])
    safe_create_index(
        "uq_billing_credit_notes_refund_id",
        "billing_credit_notes",
        ["refund_id"],
        unique=True,
        postgresql_where="refund_id IS NOT NULL",
    )

    # 17. billing_disputes
    safe_create_table(
        "billing_disputes",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("payment_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_payments.id", ondelete="SET NULL"), nullable=True),
            sa.Column("gateway_mode", sa.String(length=16), nullable=False),
            sa.Column("razorpay_dispute_id", sa.String(length=100), nullable=False),
            sa.Column("razorpay_payment_id", sa.String(length=100), nullable=False),
            sa.Column("amount_paise", sa.BigInteger(), nullable=False),
            sa.Column("currency", sa.String(length=10), nullable=False, server_default=sa.text("'INR'")),
            sa.Column("reason_code", sa.String(length=100), nullable=True),
            sa.Column("phase", sa.String(length=50), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'open'")),
            sa.Column("respond_by", sa.DateTime(timezone=True), nullable=True),
            sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("provider_payload_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_disputes_company_id", "billing_disputes", ["company_id"])
    safe_create_index("ix_billing_disputes_payment_id", "billing_disputes", ["payment_id"])
    safe_create_index("ix_billing_disputes_razorpay_payment_id", "billing_disputes", ["razorpay_payment_id"])
    safe_create_index("ix_billing_disputes_status", "billing_disputes", ["status"])
    safe_create_index("uq_billing_disputes_rzp_id", "billing_disputes", ["razorpay_dispute_id"], unique=True)

    # 18. billing_webhook_events
    safe_create_table(
        "billing_webhook_events",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="SET NULL"), nullable=True),
            sa.Column("gateway_mode", sa.String(length=16), nullable=False),
            sa.Column("provider", sa.String(length=32), nullable=False, server_default=sa.text("'razorpay'")),
            sa.Column("event_id", sa.String(length=128), nullable=True),
            sa.Column("payload_hash", sa.String(length=64), nullable=False),
            sa.Column("event_type", sa.String(length=80), nullable=False),
            sa.Column("razorpay_order_id", sa.String(length=100), nullable=True),
            sa.Column("razorpay_payment_id", sa.String(length=100), nullable=True),
            sa.Column("razorpay_subscription_id", sa.String(length=100), nullable=True),
            sa.Column("razorpay_refund_id", sa.String(length=100), nullable=True),
            sa.Column("signature_verified", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("raw_headers_json", sa.JSON(), nullable=True),
            sa.Column("raw_payload_json", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'RECEIVED'")),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("5")),
            sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("processing_log_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_webhook_events_company_id", "billing_webhook_events", ["company_id"])
    safe_create_index("ix_billing_webhook_events_event_type", "billing_webhook_events", ["event_type"])
    safe_create_index("ix_billing_webhook_events_razorpay_order_id", "billing_webhook_events", ["razorpay_order_id"])
    safe_create_index("ix_billing_webhook_events_razorpay_payment_id", "billing_webhook_events", ["razorpay_payment_id"])
    safe_create_index("ix_billing_webhook_events_razorpay_subscription_id", "billing_webhook_events", ["razorpay_subscription_id"])
    safe_create_index("ix_billing_webhook_events_razorpay_refund_id", "billing_webhook_events", ["razorpay_refund_id"])
    safe_create_index("ix_billing_webhook_events_status", "billing_webhook_events", ["status"])
    safe_create_index("ix_billing_webhook_status_retry", "billing_webhook_events", ["status", "next_retry_at"])
    safe_create_index("ix_billing_webhook_payload_hash", "billing_webhook_events", ["payload_hash"])
    safe_create_index(
        "uq_billing_webhook_provider_event_id",
        "billing_webhook_events",
        ["provider", "event_id"],
        unique=True,
        postgresql_where="event_id IS NOT NULL",
    )

    # 19. billing_coupon_redemptions
    safe_create_table(
        "billing_coupon_redemptions",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("coupon_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_coupons.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("checkout_session_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_checkout_sessions.id", ondelete="SET NULL"), nullable=True),
            sa.Column("payment_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_payments.id", ondelete="SET NULL"), nullable=True),
            sa.Column("discount_paise", sa.BigInteger(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False, server_default=sa.text("'reserved'")),
            sa.Column("redeemed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_coupon_redemptions_coupon_id", "billing_coupon_redemptions", ["coupon_id"])
    safe_create_index("ix_billing_coupon_redemptions_company_id", "billing_coupon_redemptions", ["company_id"])
    safe_create_index(
        "uq_billing_coupon_redemption_session",
        "billing_coupon_redemptions",
        ["coupon_id", "checkout_session_id"],
        unique=True,
        postgresql_where="checkout_session_id IS NOT NULL",
    )

    # 20. billing_entitlements
    safe_create_table(
        "billing_entitlements",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("subscription_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("billing_subscriptions.id", ondelete="SET NULL"), nullable=True),
            sa.Column("plan_code", sa.String(length=100), nullable=False, server_default=sa.text("'trial'")),
            sa.Column("max_employees", sa.Integer(), nullable=False, server_default=sa.text("50")),
            sa.Column("enabled_modules", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("max_active_jobs", sa.Integer(), nullable=True),
            sa.Column("max_ai_requests_monthly", sa.Integer(), nullable=True),
            sa.Column("max_storage_mb", sa.Integer(), nullable=True),
            sa.Column("read_only_mode", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("effective_until", sa.DateTime(timezone=True), nullable=True),
            sa.Column("source", sa.String(length=32), nullable=False, server_default=sa.text("'subscription'")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_entitlements_company_id", "billing_entitlements", ["company_id"], unique=True)

    # 21. billing_usage
    safe_create_table(
        "billing_usage",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("period_key", sa.String(length=16), nullable=False),
            sa.Column("active_employees_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("active_jobs_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("ai_requests_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("storage_used_mb", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("company_id", "period_key", name="uq_billing_usage_company_period"),
        ],
    )
    safe_create_index("ix_billing_usage_company_id", "billing_usage", ["company_id"])

    # 22. billing_idempotency_keys
    safe_create_table(
        "billing_idempotency_keys",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=True),
            sa.Column("scope", sa.String(length=64), nullable=False),
            sa.Column("idempotency_key", sa.String(length=128), nullable=False),
            sa.Column("request_hash", sa.String(length=64), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False, server_default=sa.text("'IN_PROGRESS'")),
            sa.Column("response_status", sa.Integer(), nullable=True),
            sa.Column("response_body_json", sa.JSON(), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("company_id", "scope", "idempotency_key", name="uq_billing_idempotency_scope_key", postgresql_nulls_not_distinct=True),
        ],
    )
    safe_create_index("ix_billing_idempotency_keys_company_id", "billing_idempotency_keys", ["company_id"])

    # 23. billing_reconciliation_runs
    safe_create_table(
        "billing_reconciliation_runs",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("gateway_mode", sa.String(length=16), nullable=False),
            sa.Column("trigger_source", sa.String(length=32), nullable=False, server_default=sa.text("'scheduled'")),
            sa.Column("triggered_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("status", sa.String(length=36), nullable=False, server_default=sa.text("'RUNNING'")),
            sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
            sa.Column("window_end", sa.DateTime(timezone=True), nullable=False),
            sa.Column("orders_checked", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("payments_checked", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("subscriptions_checked", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("refunds_checked", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("auto_recovered_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("discrepancies_found", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("discrepancies_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("summary_json", sa.JSON(), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        ],
    )

    # 24. billing_audit_logs
    safe_create_table(
        "billing_audit_logs",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="SET NULL"), nullable=True),
            sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("actor_role", sa.String(length=50), nullable=True),
            sa.Column("actor_email", sa.String(length=255), nullable=True),
            sa.Column("action", sa.String(length=100), nullable=False),
            sa.Column("resource_type", sa.String(length=64), nullable=False),
            sa.Column("resource_id", sa.String(length=100), nullable=True),
            sa.Column("gateway_mode", sa.String(length=16), nullable=True),
            sa.Column("before_state_json", sa.JSON(), nullable=True),
            sa.Column("after_state_json", sa.JSON(), nullable=True),
            sa.Column("ip_address", sa.String(length=64), nullable=True),
            sa.Column("user_agent", sa.String(length=255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_audit_logs_company_id", "billing_audit_logs", ["company_id"])
    safe_create_index("ix_billing_audit_logs_action", "billing_audit_logs", ["action"])
    safe_create_index("ix_billing_audit_company_created", "billing_audit_logs", ["company_id", "created_at"])
    safe_create_index("ix_billing_audit_resource", "billing_audit_logs", ["resource_type", "resource_id"])

    # 25. billing_notification_logs
    safe_create_table(
        "billing_notification_logs",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("event_type", sa.String(length=64), nullable=False),
            sa.Column("recipient_email", sa.String(length=255), nullable=False),
            sa.Column("dedupe_key", sa.String(length=180), nullable=False, unique=True),
            sa.Column("subject", sa.String(length=255), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False, server_default=sa.text("'PENDING'")),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("metadata_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_billing_notification_logs_company_id", "billing_notification_logs", ["company_id"])
    safe_create_index("ix_billing_notification_logs_event_type", "billing_notification_logs", ["event_type"])

    # Seed default configurable policy row idempotently
    if table_exists("billing_platform_policies", bind=bind):
        has_policy = bind.execute(sa.text("SELECT 1 FROM billing_platform_policies WHERE policy_key = 'default' LIMIT 1")).scalar()
        if not has_policy:
            bind.execute(
                sa.text(
                    """
                    INSERT INTO billing_platform_policies (
                        id, policy_key, trial_days, grace_period_days, checkout_session_ttl_minutes,
                        allow_self_serve_downgrade, downgrade_timing, upgrade_proration_enabled,
                        recurring_subscriptions_enabled, free_plan_enabled, expired_access_mode,
                        default_sac_code, gst_enabled, invoice_terms
                    ) VALUES (
                        CAST(:id AS uuid), 'default', 14, 7, 30,
                        true, 'end_of_cycle', false,
                        false, false, 'billing_and_read_only',
                        '998314', true,
                        'Subject to EquinoxSphere Terms of Service. Statutory GST treatment is subject to independent CA verification.'
                    )
                    """
                ),
                {"id": str(uuid.uuid4())},
            )

    # Backfill billing_plans and billing_plan_prices from existing subscription_plans rows
    if table_exists("subscription_plans", bind=bind) and table_exists("billing_plans", bind=bind):
        rows = bind.execute(
            sa.text(
                """
                SELECT id, plan_id, plan_code, name, description, currency,
                       base_monthly_price, included_employees, per_employee_monthly_price,
                       yearly_discount_percent, tax_rate_percent, min_employees, max_employees,
                       is_active, is_popular, is_custom, display_order, features
                FROM subscription_plans
                ORDER BY display_order ASC
                """
            )
        ).fetchall()

        for row in rows:
            existing_bp = bind.execute(
                sa.text("SELECT id FROM billing_plans WHERE legacy_plan_id = :pid OR code = :pcode LIMIT 1"),
                {"pid": row.plan_id, "pcode": row.plan_code},
            ).scalar()
            if existing_bp is None:
                bp_id = str(row.id)
                entitlements = {
                    "core_hr": True,
                    "attendance": True,
                    "leave": True,
                    "payroll": row.plan_code in {"business_hr", "enterprise"} or row.plan_id in {"growth", "enterprise"},
                    "recruitment": True,
                    "ai_copilot": row.plan_code in {"business_hr", "enterprise"} or row.plan_id in {"growth", "enterprise"},
                    "ai_interview": row.plan_code in {"business_hr", "enterprise"} or row.plan_id in {"growth", "enterprise"},
                    "advanced_analytics": row.plan_code == "enterprise" or row.plan_id == "enterprise",
                    "multi_org": row.plan_code == "enterprise" or row.plan_id == "enterprise",
                    "max_active_jobs": None if row.plan_code == "enterprise" else (50 if row.plan_code == "business_hr" else 10),
                    "max_ai_requests_monthly": None if row.plan_code == "enterprise" else (2500 if row.plan_code == "business_hr" else 500),
                    "max_storage_mb": None if row.plan_code == "enterprise" else (25600 if row.plan_code == "business_hr" else 5120),
                }
                feats = row.features if isinstance(row.features, list) else []
                bind.execute(
                    sa.text(
                        """
                        INSERT INTO billing_plans (
                            id, legacy_plan_id, code, name, description, plan_type,
                            is_active, is_popular, is_custom, is_trial_eligible, trial_days,
                            included_employees, min_employees, max_employees, display_order,
                            entitlements_json, features_json
                        ) VALUES (
                            CAST(:id AS uuid), :legacy_plan_id, :code, :name, :description, :plan_type,
                            :is_active, :is_popular, :is_custom, :is_trial_eligible, 14,
                            :included_employees, :min_employees, :max_employees, :display_order,
                            CAST(:entitlements_json AS json), CAST(:features_json AS json)
                        )
                        """
                    ),
                    {
                        "id": bp_id,
                        "legacy_plan_id": row.plan_id,
                        "code": row.plan_code,
                        "name": row.name,
                        "description": row.description,
                        "plan_type": "custom" if row.is_custom else "standard",
                        "is_active": bool(row.is_active),
                        "is_popular": bool(row.is_popular),
                        "is_custom": bool(row.is_custom),
                        "is_trial_eligible": not bool(row.is_custom),
                        "included_employees": int(row.included_employees or 50),
                        "min_employees": int(row.min_employees or 1),
                        "max_employees": int(row.max_employees) if row.max_employees is not None else None,
                        "display_order": int(row.display_order or 0),
                        "entitlements_json": json.dumps(entitlements),
                        "features_json": json.dumps(feats),
                    },
                )
                for cycle, y_disc in (("monthly", Decimal("0.00")), ("yearly", Decimal(str(row.yearly_discount_percent or 0)))):
                    bind.execute(
                        sa.text(
                            """
                            INSERT INTO billing_plan_prices (
                                id, plan_id, gateway_mode, currency, billing_cycle,
                                base_amount_paise, per_employee_amount_paise,
                                yearly_discount_percent, tax_rate_percent, is_active
                            ) VALUES (
                                CAST(:id AS uuid), CAST(:plan_id AS uuid), 'all', :currency, :billing_cycle,
                                :base_amount_paise, :per_employee_amount_paise,
                                CAST(:yearly_discount_percent AS numeric), CAST(:tax_rate_percent AS numeric), true
                            )
                            """
                        ),
                        {
                            "id": str(uuid.uuid4()),
                            "plan_id": bp_id,
                            "currency": (row.currency or "INR").upper(),
                            "billing_cycle": cycle,
                            "base_amount_paise": _paise(row.base_monthly_price),
                            "per_employee_amount_paise": _paise(row.per_employee_monthly_price),
                            "yearly_discount_percent": str(y_disc),
                            "tax_rate_percent": str(row.tax_rate_percent or Decimal("18.00")),
                        },
                    )


def downgrade() -> None:
    for tbl in (
        "billing_notification_logs",
        "billing_audit_logs",
        "billing_reconciliation_runs",
        "billing_idempotency_keys",
        "billing_usage",
        "billing_entitlements",
        "billing_coupon_redemptions",
        "billing_webhook_events",
        "billing_disputes",
        "billing_credit_notes",
        "billing_refunds",
        "billing_invoice_items",
        "billing_invoices",
        "billing_payment_attempts",
        "billing_payments",
        "billing_orders",
        "billing_subscription_events",
        "billing_subscription_items",
        "billing_subscriptions",
        "billing_checkout_sessions",
        "billing_coupons",
        "billing_customers",
        "billing_plan_prices",
        "billing_plans",
        "billing_platform_policies",
    ):
        safe_drop_table(tbl)
