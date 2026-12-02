"""Add database-backed subscription_plans catalog and detailed order fields on payment_transactions.

Revision ID: f2a3b4c5d6e7
Revises: f1e2d3c4b5a6
Create Date: 2026-12-02 15:15:00.000000
"""

from __future__ import annotations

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
    safe_add_column,
    safe_create_index,
    safe_create_table,
    safe_drop_column,
    safe_drop_index,
    safe_drop_table,
    table_exists,
)

revision: str = "f2a3b4c5d6e7"
down_revision: Union[str, None] = "f1e2d3c4b5a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_DEFAULT_SUBSCRIPTION_PLANS = [
    {
        "id": str(uuid.UUID("10000000-0000-4000-8000-000000000001")),
        "plan_id": "starter",
        "plan_code": "starter_hr",
        "name": "Starter HR",
        "description": "Core HR, attendance, and employee directory for growing teams.",
        "currency": "INR",
        "base_monthly_price": "2499.00",
        "included_employees": 50,
        "per_employee_monthly_price": "39.00",
        "yearly_discount_percent": "20.00",
        "tax_rate_percent": "18.00",
        "min_employees": 1,
        "max_employees": 100000,
        "is_active": True,
        "is_popular": False,
        "is_custom": False,
        "display_order": 1,
        "features": [
            "50 employees included",
            "₹39 per additional employee per month",
            "Core Employee Management & Directory",
            "Attendance & Leave Tracking",
            "Basic Reports & Analytics",
        ],
    },
    {
        "id": str(uuid.UUID("10000000-0000-4000-8000-000000000002")),
        "plan_id": "growth",
        "plan_code": "business_hr",
        "name": "Business HR",
        "description": "Full payroll compliance, workflows, and multi-stage approvals.",
        "currency": "INR",
        "base_monthly_price": "4999.00",
        "included_employees": 50,
        "per_employee_monthly_price": "69.00",
        "yearly_discount_percent": "20.00",
        "tax_rate_percent": "18.00",
        "min_employees": 1,
        "max_employees": 100000,
        "is_active": True,
        "is_popular": True,
        "is_custom": False,
        "display_order": 2,
        "features": [
            "50 employees included",
            "₹69 per additional employee per month",
            "Automated Payroll & Statutory Compliance",
            "AI Recruiter & Performance Review Cycles",
            "Multi-Stage Approvals & Priority Support",
        ],
    },
    {
        "id": str(uuid.UUID("10000000-0000-4000-8000-000000000003")),
        "plan_id": "enterprise",
        "plan_code": "enterprise",
        "name": "Enterprise",
        "description": "Custom SLAs, multi-entity setup, and dedicated deployment.",
        "currency": "INR",
        "base_monthly_price": "9999.00",
        "included_employees": 50,
        "per_employee_monthly_price": "0.00",
        "yearly_discount_percent": "20.00",
        "tax_rate_percent": "18.00",
        "min_employees": 1,
        "max_employees": None,
        "is_active": True,
        "is_popular": False,
        "is_custom": True,
        "display_order": 3,
        "features": [
            "Custom employee limits",
            "Custom contract and volume pricing",
            "Dedicated onboarding and SLA",
            "Full HR, Payroll & AI Workforce Intelligence",
        ],
    },
]


def upgrade() -> None:
    bind = get_bind()

    safe_create_table(
        "subscription_plans",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("plan_id", sa.String(length=100), nullable=False),
            sa.Column("plan_code", sa.String(length=100), nullable=False),
            sa.Column("name", sa.String(length=150), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("currency", sa.String(length=10), nullable=False, server_default=sa.text("'INR'")),
            sa.Column("base_monthly_price", sa.Numeric(12, 2), nullable=False),
            sa.Column("included_employees", sa.Integer(), nullable=False, server_default=sa.text("50")),
            sa.Column("per_employee_monthly_price", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0.00")),
            sa.Column("yearly_discount_percent", sa.Numeric(5, 2), nullable=False, server_default=sa.text("20.00")),
            sa.Column("tax_rate_percent", sa.Numeric(5, 2), nullable=False, server_default=sa.text("18.00")),
            sa.Column("min_employees", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("max_employees", sa.Integer(), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("is_popular", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("is_custom", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("display_order", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("features", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ],
    )
    safe_create_index("ix_subscription_plans_plan_id", "subscription_plans", ["plan_id"], unique=True)
    safe_create_index("ix_subscription_plans_plan_code", "subscription_plans", ["plan_code"], unique=True)

    if table_exists("subscription_plans", bind=bind):
        for plan in _DEFAULT_SUBSCRIPTION_PLANS:
            exists = bind.execute(
                sa.text("SELECT 1 FROM subscription_plans WHERE plan_id = :pid OR plan_code = :pcode LIMIT 1"),
                {"pid": plan["plan_id"], "pcode": plan["plan_code"]},
            ).scalar()
            if not exists:
                bind.execute(
                    sa.text(
                        """
                        INSERT INTO subscription_plans (
                            id, plan_id, plan_code, name, description, currency,
                            base_monthly_price, included_employees, per_employee_monthly_price,
                            yearly_discount_percent, tax_rate_percent, min_employees, max_employees,
                            is_active, is_popular, is_custom, display_order, features
                        ) VALUES (
                            CAST(:id AS uuid), :plan_id, :plan_code, :name, :description, :currency,
                            CAST(:base_monthly_price AS numeric), :included_employees, CAST(:per_employee_monthly_price AS numeric),
                            CAST(:yearly_discount_percent AS numeric), CAST(:tax_rate_percent AS numeric), :min_employees, :max_employees,
                            :is_active, :is_popular, :is_custom, :display_order, CAST(:features AS json)
                        )
                        """
                    ),
                    {
                        **plan,
                        "features": json.dumps(plan["features"]),
                    },
                )

    safe_add_column("payment_transactions", sa.Column("plan_code", sa.String(length=100), nullable=True))
    safe_add_column("payment_transactions", sa.Column("plan_name", sa.String(length=150), nullable=True))
    safe_add_column("payment_transactions", sa.Column("checkout_reference", sa.String(length=120), nullable=True))
    safe_add_column("payment_transactions", sa.Column("receipt", sa.String(length=64), nullable=True))
    safe_add_column("payment_transactions", sa.Column("employee_count", sa.Integer(), nullable=True))
    safe_add_column("payment_transactions", sa.Column("base_amount", sa.Numeric(12, 2), nullable=True))
    safe_add_column(
        "payment_transactions",
        sa.Column("discount_amount", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0.00")),
    )
    safe_add_column(
        "payment_transactions",
        sa.Column("tax_amount", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0.00")),
    )
    safe_add_column("payment_transactions", sa.Column("total_amount", sa.Numeric(12, 2), nullable=True))
    safe_add_column("payment_transactions", sa.Column("gateway_mode", sa.String(length=16), nullable=True))

    safe_create_index("ix_payment_transactions_plan_code", "payment_transactions", ["plan_code"], unique=False)
    safe_create_index("ix_payment_transactions_checkout_reference", "payment_transactions", ["checkout_reference"], unique=False)
    safe_create_index("ix_payment_transactions_receipt", "payment_transactions", ["receipt"], unique=True)
    safe_create_index(
        "uq_payment_transactions_company_checkout_ref",
        "payment_transactions",
        ["company_id", "checkout_reference"],
        unique=True,
        postgresql_where="checkout_reference IS NOT NULL",
    )


def downgrade() -> None:
    safe_drop_index("uq_payment_transactions_company_checkout_ref", "payment_transactions")
    safe_drop_index("ix_payment_transactions_receipt", "payment_transactions")
    safe_drop_index("ix_payment_transactions_checkout_reference", "payment_transactions")
    safe_drop_index("ix_payment_transactions_plan_code", "payment_transactions")

    for col in (
        "gateway_mode",
        "total_amount",
        "tax_amount",
        "discount_amount",
        "base_amount",
        "employee_count",
        "receipt",
        "checkout_reference",
        "plan_name",
        "plan_code",
    ):
        safe_drop_column("payment_transactions", col)

    safe_drop_index("ix_subscription_plans_plan_code", "subscription_plans")
    safe_drop_index("ix_subscription_plans_plan_id", "subscription_plans")
    safe_drop_table("subscription_plans")
