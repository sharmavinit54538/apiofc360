"""Add un-migrated leave policy assignment/history tables, payout webhook ledger, and CA signoff log.

Revision ID: 20261207100002
Revises: 20261207100001
"""

from __future__ import annotations

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine.mock import MockConnection

revision = "20261207100002"
down_revision = "20261207100001"
branch_labels = None
depends_on = None


def _has_table(bind, table_name: str, *, offline_default: bool = False) -> bool:
    if context.is_offline_mode() or isinstance(bind, MockConnection):
        return offline_default
    return bool(sa.inspect(bind).has_table(table_name, schema="public"))


def _has_column(bind, table_name: str, column_name: str, *, offline_default: bool = False) -> bool:
    if context.is_offline_mode() or isinstance(bind, MockConnection):
        return offline_default
    return any(col["name"] == column_name for col in sa.inspect(bind).get_columns(table_name, schema="public"))


def upgrade() -> None:
    bind = op.get_bind()

    if not _has_table(bind, "leave_policy_assignment_rules"):
        op.create_table(
            "leave_policy_assignment_rules",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("leave_policy_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("leave_policies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("department", sa.String(100), nullable=True),
            sa.Column("designation", sa.String(100), nullable=True),
            sa.Column("employment_type", sa.String(30), nullable=True),
            sa.Column("work_location", sa.String(100), nullable=True),
            sa.Column("branch_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("branches.id", ondelete="SET NULL"), nullable=True),
            sa.Column("priority", sa.Integer, nullable=False, server_default=sa.text("0")),
            sa.Column("effective_from", sa.Date, nullable=True),
            sa.Column("effective_to", sa.Date, nullable=True),
            sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.text("true")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_leave_policy_assignment_rules_company", "leave_policy_assignment_rules", ["company_id"])
        op.create_index("ix_leave_policy_assignment_rules_leave_policy", "leave_policy_assignment_rules", ["leave_policy_id"])

    if not _has_table(bind, "employee_leave_policy_assignments"):
        op.create_table(
            "employee_leave_policy_assignments",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("employee_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
            sa.Column("leave_policy_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("leave_policies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("assignment_rule_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("leave_policy_assignment_rules.id", ondelete="SET NULL"), nullable=True),
            sa.Column("allocated_days", sa.Numeric(6, 1), nullable=False),
            sa.Column("assigned_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("assignment_reason", sa.String(255), nullable=True),
            sa.Column("is_manual_override", sa.Boolean, nullable=False, server_default=sa.text("false")),
            sa.Column("effective_from", sa.Date, nullable=False),
            sa.Column("effective_to", sa.Date, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("employee_id", "leave_policy_id", "effective_from", name="uq_emp_leave_policy_assignment"),
        )
        op.create_index("ix_employee_leave_policy_assignments_employee", "employee_leave_policy_assignments", ["employee_id"])
        op.create_index("ix_employee_leave_policy_assignments_company", "employee_leave_policy_assignments", ["company_id"])

    if not _has_table(bind, "leave_policy_versions"):
        op.create_table(
            "leave_policy_versions",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("leave_policy_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("leave_policies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column("days_allowed", sa.Numeric(5, 2), nullable=False),
            sa.Column("description", sa.String(255), nullable=True),
            sa.Column("leave_type", sa.String(50), nullable=True),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("auto_approve_enabled", sa.Boolean, nullable=False),
            sa.Column("max_auto_approve_days", sa.Numeric(6, 2), nullable=False),
            sa.Column("min_advance_notice_days", sa.Integer, nullable=False),
            sa.Column("max_team_absent_pct", sa.Numeric(5, 2), nullable=False),
            sa.Column("check_holiday_roster_clash", sa.Boolean, nullable=False),
            sa.Column("sandwich_rule_enabled", sa.Boolean, nullable=False),
            sa.Column("version_number", sa.Integer, nullable=False),
            sa.Column("changed_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("change_reason", sa.String(500), nullable=True),
            sa.Column("effective_from", sa.Date, nullable=False),
            sa.Column("effective_to", sa.Date, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_leave_policy_versions_policy", "leave_policy_versions", ["leave_policy_id"])
        op.create_index("ix_leave_policy_versions_company", "leave_policy_versions", ["company_id"])

    if not _has_table(bind, "employee_leave_policy_history"):
        op.create_table(
            "employee_leave_policy_history",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("employee_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
            sa.Column("employee_leave_policy_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("employee_leave_policies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("leave_type", sa.String(50), nullable=False),
            sa.Column("total_days", sa.Numeric(6, 1), nullable=False),
            sa.Column("used_days", sa.Numeric(6, 1), nullable=False),
            sa.Column("carry_forward", sa.Boolean, nullable=False),
            sa.Column("auto_approve_enabled", sa.Boolean, nullable=True),
            sa.Column("max_auto_approve_days", sa.Numeric(6, 2), nullable=True),
            sa.Column("min_advance_notice_days", sa.Integer, nullable=True),
            sa.Column("max_team_absent_pct", sa.Numeric(5, 2), nullable=True),
            sa.Column("check_holiday_roster_clash", sa.Boolean, nullable=True),
            sa.Column("sandwich_rule_enabled", sa.Boolean, nullable=True),
            sa.Column("encashable", sa.Boolean, nullable=True),
            sa.Column("encashable_days", sa.Numeric(6, 1), nullable=True),
            sa.Column("encashment_base", sa.String(10), nullable=False),
            sa.Column("encashment_divisor", sa.Integer, nullable=False),
            sa.Column("effective_from", sa.Date, nullable=True),
            sa.Column("effective_to", sa.Date, nullable=True),
            sa.Column("changed_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("change_type", sa.String(20), nullable=False),
            sa.Column("change_reason", sa.String(500), nullable=True),
            sa.Column("related_leave_request_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("leave_requests.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_employee_leave_policy_history_employee", "employee_leave_policy_history", ["employee_id"])
        op.create_index("ix_employee_leave_policy_history_company", "employee_leave_policy_history", ["company_id"])
        op.create_index("ix_employee_leave_policy_history_policy", "employee_leave_policy_history", ["employee_leave_policy_id"])

    if not _has_column(bind, "payment_batches", "provider_code"):
        op.add_column("payment_batches", sa.Column("provider_code", sa.String(40), nullable=True))
    if not _has_column(bind, "payment_batch_items", "provider_code"):
        op.add_column("payment_batch_items", sa.Column("provider_code", sa.String(40), nullable=True))
    if not _has_column(bind, "payment_batch_items", "provider_payout_id"):
        op.add_column("payment_batch_items", sa.Column("provider_payout_id", sa.String(120), nullable=True))
        op.create_index("ix_payment_batch_items_provider_payout_id", "payment_batch_items", ["provider_payout_id"])

    if not _has_table(bind, "payout_webhook_events"):
        op.create_table(
            "payout_webhook_events",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("provider", sa.String(40), nullable=False),
            sa.Column("event_id", sa.String(128), nullable=False),
            sa.Column("event_type", sa.String(64), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=True),
            sa.Column("batch_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("payment_batches.id", ondelete="SET NULL"), nullable=True),
            sa.Column("item_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("payment_batch_items.id", ondelete="SET NULL"), nullable=True),
            sa.Column("provider_payout_id", sa.String(120), nullable=True),
            sa.Column("utr_number", sa.String(120), nullable=True),
            sa.Column("amount_paise", sa.BigInteger, nullable=True),
            sa.Column("signature_valid", sa.Boolean, nullable=False, server_default=sa.text("false")),
            sa.Column("payload_sha256", sa.String(64), nullable=False),
            sa.Column("status", sa.String(30), nullable=False, server_default=sa.text("'PROCESSED'")),
            sa.Column("processing_note", sa.String(500), nullable=True),
            sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("provider", "event_id", name="uq_payout_webhook_provider_event"),
        )
        op.create_index("ix_payout_webhook_company_batch", "payout_webhook_events", ["company_id", "batch_id"])

    if not _has_table(bind, "statutory_compliance_signoffs"):
        op.create_table(
            "statutory_compliance_signoffs",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("config_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("statutory_compliance_configs.id", ondelete="SET NULL"), nullable=True),
            sa.Column("status", sa.String(40), nullable=False, server_default=sa.text("'APPROVED'")),
            sa.Column("is_external_reviewer", sa.Boolean, nullable=False, server_default=sa.text("true")),
            sa.Column("reviewer_name", sa.String(150), nullable=False),
            sa.Column("reviewer_qualification", sa.String(100), nullable=False),
            sa.Column("reviewer_membership_no", sa.String(80), nullable=False),
            sa.Column("reviewer_organization", sa.String(200), nullable=False),
            sa.Column("reviewer_email", sa.String(200), nullable=True),
            sa.Column("review_date", sa.Date, nullable=False),
            sa.Column("expiry_date", sa.Date, nullable=True),
            sa.Column("jurisdictions", sa.JSON, nullable=False),
            sa.Column("scopes", sa.JSON, nullable=False),
            sa.Column("rule_versions", sa.JSON, nullable=False),
            sa.Column("rule_snapshot_hash", sa.String(64), nullable=False),
            sa.Column("official_references", sa.JSON, nullable=False),
            sa.Column("certificate_ref", sa.String(120), nullable=False),
            sa.Column("evidence_ref", sa.String(500), nullable=False),
            sa.Column("formula_version", sa.String(50), nullable=True),
            sa.Column("scope_limitations", sa.String(1000), nullable=True),
            sa.Column("comments", sa.String(1000), nullable=True),
            sa.Column("submitted_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("submitted_by_role", sa.String(50), nullable=True),
            sa.Column("superseded_by_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("invalidation_reason", sa.String(500), nullable=True),
            sa.Column("invalidated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_scs_company_status", "statutory_compliance_signoffs", ["company_id", "status"])
        op.create_index("ix_scs_company_snapshot", "statutory_compliance_signoffs", ["company_id", "rule_snapshot_hash"])


def downgrade() -> None:
    bind = op.get_bind()
    if _has_table(bind, "statutory_compliance_signoffs", offline_default=True):
        op.drop_index("ix_scs_company_snapshot", table_name="statutory_compliance_signoffs")
        op.drop_index("ix_scs_company_status", table_name="statutory_compliance_signoffs")
        op.drop_table("statutory_compliance_signoffs")
    if _has_table(bind, "payout_webhook_events", offline_default=True):
        op.drop_index("ix_payout_webhook_company_batch", table_name="payout_webhook_events")
        op.drop_table("payout_webhook_events")
    if _has_column(bind, "payment_batch_items", "provider_payout_id", offline_default=True):
        op.drop_index("ix_payment_batch_items_provider_payout_id", table_name="payment_batch_items")
        op.drop_column("payment_batch_items", "provider_payout_id")
    if _has_column(bind, "payment_batch_items", "provider_code", offline_default=True):
        op.drop_column("payment_batch_items", "provider_code")
    if _has_column(bind, "payment_batches", "provider_code", offline_default=True):
        op.drop_column("payment_batches", "provider_code")
    for tbl in (
        "employee_leave_policy_history",
        "leave_policy_versions",
        "employee_leave_policy_assignments",
        "leave_policy_assignment_rules",
    ):
        if _has_table(bind, tbl, offline_default=True):
            op.drop_table(tbl)
