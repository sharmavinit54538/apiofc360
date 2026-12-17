"""Repair at most two absent ORM tables on databases already at the old head.

Revision ID: 20261205140000
Revises: 20261205130000

The preceding migrations declare every registered table, but a database can
carry the old head while two physical tables are absent. This forward-only
revision creates *only* missing tables, including their ORM-defined indexes and
foreign keys. Existing tables and customer rows are never altered. The guard
refuses a larger drift, which needs a separate investigation.
"""
from __future__ import annotations

import logging

from alembic import op
import sqlalchemy as sa

import app.models  # noqa: F401 - register the complete model inventory
from app.db.base import Base

revision = "20261205140000"
down_revision = "20261205130000"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.repair_missing_registered_tables")

# Tables introduced in revisions after 20261205140000 must not be treated as
# missing at this historical revision.
_POST_20261205140000_TABLES = {
    # Created by 20261207100002. They must not count as drift at this revision.
    "payout_webhook_events",
    "statutory_compliance_signoffs",
    # Created by 20261208100000. The ORM registry includes these future tables.
    "roster_policies",
    "employee_weekly_off_schedules",
    "roster_staffing_rules",
    "shift_rotation_patterns",
    "shift_rotation_assignments",
    "roster_templates",
    "roster_template_versions",
    "shift_swap_requests",
    "roster_audit_logs",
    "roster_notification_outbox",
    "scheduled_job_executions",
    "fnf_gratuity_authorizations",
    "employee_form11_declarations",
    "employee_international_worker_profiles",
    "pf_higher_wage_authorizations",
    "payroll_financial_reservations",
    "payroll_financial_reversals",
    "payroll_financial_sources",
    "employee_leave_policy_assignments",
    "employee_leave_policy_history",
    "leave_policy_assignment_rules",
    "leave_policy_versions",
    # Created by 20261209090000 and 20261209150000.
    "visitor_idempotency_keys",
    "job_requisition_approval_history",
    # Created by 20261210143000.
    "attendance_sessions",
    # Created by 20261215160000.
    "billing_platform_policies",
    "billing_plans",
    "billing_plan_prices",
    "billing_customers",
    "billing_coupons",
    "billing_checkout_sessions",
    "billing_subscriptions",
    "billing_subscription_items",
    "billing_subscription_events",
    "billing_orders",
    "billing_payments",
    "billing_payment_attempts",
    "billing_invoices",
    "billing_invoice_items",
    "billing_refunds",
    "billing_credit_notes",
    "billing_disputes",
    "billing_webhook_events",
    "billing_coupon_redemptions",
    "billing_entitlements",
    "billing_usage",
    "billing_idempotency_keys",
    "billing_reconciliation_runs",
    "billing_audit_logs",
    "billing_notification_logs",
    # Created by 20261216120000.
    "feedback",
    "contact_leads",
    # Created by 20261217120000.
    "leave_approver_reassignments",
}


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("This repair requires PostgreSQL")
    if bind.exec_driver_sql("SELECT current_schema()").scalar_one() != "public":
        raise RuntimeError("Expected the public schema; refusing to repair another schema")

    existing = set(sa.inspect(bind).get_table_names(schema="public"))
    expected_tables = set(Base.metadata.tables) - _POST_20261205140000_TABLES
    missing_names = sorted(expected_tables - existing)
    logger.warning("Missing registered tables before repair: %s", missing_names)
    if len(missing_names) > 2:
        raise RuntimeError(f"Unexpected schema drift: {len(missing_names)} missing tables; refusing broad repair")

    if missing_names:
        # PostgreSQL DDL is transactional under Alembic's migration transaction.
        # SQLAlchemy orders dependent tables and emits their declared constraints
        # and indexes. checkfirst makes a partially repaired retry harmless.
        Base.metadata.create_all(
            bind=bind,
            tables=[Base.metadata.tables[name] for name in missing_names],
            checkfirst=True,
        )

    still_missing = set(missing_names) - set(sa.inspect(bind).get_table_names(schema="public"))
    if still_missing:
        raise RuntimeError(f"Table repair incomplete: {sorted(still_missing)}")


def downgrade() -> None:
    # No automatic destructive rollback. Retain tables and data.
    pass
