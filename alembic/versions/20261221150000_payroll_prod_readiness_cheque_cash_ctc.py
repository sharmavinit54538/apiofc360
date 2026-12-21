"""Add payroll production readiness columns, CTC reconciliation workflow, and Cheque/Cash payments.

Revision ID: 20261221150000
Revises: 20261217140000
Create Date: 2026-12-21 15:00:00.000000

Safely adds nullable/defaulted columns and new tables without modifying or dropping
any existing financial/compensation rows. Safe against both clean and partially populated databases.
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261221150000"
down_revision: Union[str, None] = "20261217140000"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(bind, table: str) -> bool:
    return sa.inspect(bind).has_table(table, schema="public")


def _cols(bind, table: str) -> set[str]:
    if not _has_table(bind, table):
        return set()
    return {c["name"] for c in sa.inspect(bind).get_columns(table, schema="public")}


def _idxs(bind, table: str) -> set[str]:
    if not _has_table(bind, table):
        return set()
    return {i["name"] for i in sa.inspect(bind).get_indexes(table, schema="public") if i.get("name")}


def _add_missing_columns(bind, table: str, specs: list[tuple[str, sa.Column]]) -> None:
    existing = _cols(bind, table)
    for col_name, col_def in specs:
        if col_name not in existing:
            op.add_column(table, col_def)
            existing.add(col_name)


def upgrade() -> None:
    bind = op.get_bind()

    _add_missing_columns(
        bind,
        "statutory_compliance_configs",
        [
            ("cash_payment_warning_threshold_paise", sa.Column("cash_payment_warning_threshold_paise", sa.BigInteger(), nullable=False, server_default=sa.text("1000000"))),
            ("rounding_policy", sa.Column("rounding_policy", sa.String(30), nullable=False, server_default=sa.text("'HALF_UP'"))),
            ("hourly_salary_basis", sa.Column("hourly_salary_basis", sa.String(40), nullable=False, server_default=sa.text("'MONTHLY_DIV_240'"))),
            ("allow_reopen_finalized_payroll", sa.Column("allow_reopen_finalized_payroll", sa.Boolean(), nullable=False, server_default=sa.text("false"))),
            ("payment_approval_required", sa.Column("payment_approval_required", sa.Boolean(), nullable=False, server_default=sa.text("true"))),
            ("overtime_weekend_enabled", sa.Column("overtime_weekend_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true"))),
            ("overtime_holiday_enabled", sa.Column("overtime_holiday_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true"))),
        ],
    )

    _add_missing_columns(
        bind,
        "salary_structures",
        [
            ("ctc_calculation_mode", sa.Column("ctc_calculation_mode", sa.String(32), nullable=False, server_default=sa.text("'LEGACY_GROSS_EQUIVALENT'"))),
        ],
    )

    _add_missing_columns(
        bind,
        "payroll_audit_logs",
        [
            ("request_correlation_id", sa.Column("request_correlation_id", sa.String(128), nullable=True)),
            ("result", sa.Column("result", sa.String(32), nullable=True)),
        ],
    )

    _add_missing_columns(
        bind,
        "compensations",
        [
            ("ctc_calculation_mode", sa.Column("ctc_calculation_mode", sa.String(32), nullable=False, server_default=sa.text("'LEGACY_GROSS_EQUIVALENT'"))),
            ("annual_gross_paise", sa.Column("annual_gross_paise", sa.BigInteger(), nullable=True)),
            ("employer_cost_annual_paise", sa.Column("employer_cost_annual_paise", sa.BigInteger(), nullable=True)),
            ("employer_pf_monthly_paise", sa.Column("employer_pf_monthly_paise", sa.BigInteger(), nullable=True)),
            ("employer_esi_monthly_paise", sa.Column("employer_esi_monthly_paise", sa.BigInteger(), nullable=True)),
            ("employer_gratuity_monthly_paise", sa.Column("employer_gratuity_monthly_paise", sa.BigInteger(), nullable=True)),
        ],
    )

    _add_missing_columns(
        bind,
        "variable_inputs",
        [
            ("source_reference", sa.Column("source_reference", sa.String(120), nullable=True)),
            ("pay_component_id", sa.Column("pay_component_id", postgresql.UUID(as_uuid=True), nullable=True)),
            ("effective_date", sa.Column("effective_date", sa.Date(), nullable=True)),
        ],
    )
    if "uq_variable_input_company_source" not in _idxs(bind, "variable_inputs"):
        op.create_index(
            "uq_variable_input_company_source",
            "variable_inputs",
            ["company_id", "period_id", "employee_id", "type", "source_reference"],
            unique=True,
            postgresql_where=sa.text("source_reference IS NOT NULL"),
        )
    insp_fks = {
        (tuple(fk["constrained_columns"]), fk["referred_table"])
        for fk in sa.inspect(bind).get_foreign_keys("variable_inputs", schema="public")
    }
    if (("pay_component_id",), "pay_components") not in insp_fks:
        op.create_foreign_key(
            "fk_variable_inputs_pay_component_id",
            "variable_inputs",
            "pay_components",
            ["pay_component_id"],
            ["id"],
            ondelete="SET NULL",
        )

    if _has_table(bind, "payment_batches"):
        op.alter_column("payment_batches", "source_account_id", existing_type=sa.String(100), nullable=True)

    _add_missing_columns(
        bind,
        "payment_batch_items",
        [
            ("cheque_number", sa.Column("cheque_number", sa.String(60), nullable=True)),
            ("cheque_date", sa.Column("cheque_date", sa.Date(), nullable=True)),
            ("cash_voucher_number", sa.Column("cash_voucher_number", sa.String(80), nullable=True)),
        ],
    )

    if not _has_table(bind, "compensation_reconciliation_proposals"):
        op.create_table(
            "compensation_reconciliation_proposals",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("employee_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
            sa.Column("compensation_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("compensations.id", ondelete="SET NULL"), nullable=True),
            sa.Column("current_stored_ctc_paise", sa.BigInteger(), nullable=False),
            sa.Column("current_monthly_gross_paise", sa.BigInteger(), nullable=False),
            sa.Column("current_employer_cost_annual_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("projected_total_cost_annual_paise", sa.BigInteger(), nullable=False),
            sa.Column("proposed_ctc_annual_paise", sa.BigInteger(), nullable=False),
            sa.Column("proposed_monthly_gross_paise", sa.BigInteger(), nullable=False),
            sa.Column("proposed_mode", sa.String(32), nullable=False, server_default=sa.text("'CTC_INCLUSIVE'")),
            sa.Column("strategy", sa.String(40), nullable=False),
            sa.Column("effective_date", sa.Date(), nullable=False),
            sa.Column("status", sa.String(30), nullable=False, server_default=sa.text("'PENDING'")),
            sa.Column("reason", sa.String(500), nullable=False),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("approved_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("rejected_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("rejection_reason", sa.String(500), nullable=True),
            sa.Column("applied_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("applied_compensation_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_comp_recon_company_status", "compensation_reconciliation_proposals", ["company_id", "status"])
        op.create_index("ix_comp_recon_employee", "compensation_reconciliation_proposals", ["employee_id"])

    if not _has_table(bind, "payroll_cheque_payments"):
        op.create_table(
            "payroll_cheque_payments",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("employee_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
            sa.Column("payroll_run_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False),
            sa.Column("payslip_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("payslips.id", ondelete="SET NULL"), nullable=True),
            sa.Column("batch_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("payment_batches.id", ondelete="SET NULL"), nullable=True),
            sa.Column("batch_item_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("payment_batch_items.id", ondelete="SET NULL"), nullable=True),
            sa.Column("company_bank_account_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("company_bank_accounts.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("amount_paise", sa.BigInteger(), nullable=False),
            sa.Column("cheque_number", sa.String(60), nullable=False),
            sa.Column("cheque_date", sa.Date(), nullable=False),
            sa.Column("issue_date", sa.Date(), nullable=True),
            sa.Column("clearance_date", sa.Date(), nullable=True),
            sa.Column("payment_reference", sa.String(120), nullable=True),
            sa.Column("bounce_reason", sa.Text(), nullable=True),
            sa.Column("remarks", sa.Text(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default=sa.text("'DRAFT'")),
            sa.Column("idempotency_key", sa.String(150), nullable=True),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("approved_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("issued_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("issued_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cleared_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("cleared_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("bounced_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("bounced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancelled_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("amount_paise > 0", name="ck_cheque_amount_positive"),
        )
        op.create_index(
            "uq_cheque_bank_number_active",
            "payroll_cheque_payments",
            ["company_id", "company_bank_account_id", "cheque_number"],
            unique=True,
            postgresql_where=sa.text("status NOT IN ('CANCELLED')"),
        )
        op.create_index(
            "uq_cheque_idempotency",
            "payroll_cheque_payments",
            ["company_id", "idempotency_key"],
            unique=True,
            postgresql_where=sa.text("idempotency_key IS NOT NULL"),
        )
        op.create_index("ix_cheque_company_run", "payroll_cheque_payments", ["company_id", "payroll_run_id"])
        op.create_index("ix_cheque_company_emp", "payroll_cheque_payments", ["company_id", "employee_id"])
        op.create_index("ix_cheque_company_status", "payroll_cheque_payments", ["company_id", "status"])

    if not _has_table(bind, "payroll_cash_payments"):
        op.create_table(
            "payroll_cash_payments",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("employee_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
            sa.Column("payroll_run_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False),
            sa.Column("payslip_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("payslips.id", ondelete="SET NULL"), nullable=True),
            sa.Column("batch_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("payment_batches.id", ondelete="SET NULL"), nullable=True),
            sa.Column("batch_item_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("payment_batch_items.id", ondelete="SET NULL"), nullable=True),
            sa.Column("amount_paise", sa.BigInteger(), nullable=False),
            sa.Column("cash_voucher_number", sa.String(80), nullable=False),
            sa.Column("payment_date", sa.Date(), nullable=True),
            sa.Column("paid_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("received_by", sa.String(150), nullable=True),
            sa.Column("receipt_attachment", sa.String(500), nullable=True),
            sa.Column("employee_acknowledgment", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("acknowledged_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("reconciled_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("compliance_warnings", sa.JSON(), nullable=True),
            sa.Column("remarks", sa.Text(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default=sa.text("'DRAFT'")),
            sa.Column("idempotency_key", sa.String(150), nullable=True),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("approved_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancelled_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("amount_paise > 0", name="ck_cash_amount_positive"),
            sa.UniqueConstraint("company_id", "cash_voucher_number", name="uq_cash_company_voucher"),
        )
        op.create_index(
            "uq_cash_idempotency",
            "payroll_cash_payments",
            ["company_id", "idempotency_key"],
            unique=True,
            postgresql_where=sa.text("idempotency_key IS NOT NULL"),
        )
        op.create_index("ix_cash_company_run", "payroll_cash_payments", ["company_id", "payroll_run_id"])
        op.create_index("ix_cash_company_emp", "payroll_cash_payments", ["company_id", "employee_id"])
        op.create_index("ix_cash_company_status", "payroll_cash_payments", ["company_id", "status"])


def downgrade() -> None:
    op.drop_table("payroll_cash_payments")
    op.drop_table("payroll_cheque_payments")
    op.drop_table("compensation_reconciliation_proposals")
    for col in ("cash_voucher_number", "cheque_date", "cheque_number"):
        op.drop_column("payment_batch_items", col)
    op.drop_constraint("fk_variable_inputs_pay_component_id", "variable_inputs", type_="foreignkey")
    op.drop_index("uq_variable_input_company_source", table_name="variable_inputs")
    for col in ("effective_date", "pay_component_id", "source_reference"):
        op.drop_column("variable_inputs", col)
    for col in (
        "employer_gratuity_monthly_paise",
        "employer_esi_monthly_paise",
        "employer_pf_monthly_paise",
        "employer_cost_annual_paise",
        "annual_gross_paise",
        "ctc_calculation_mode",
    ):
        op.drop_column("compensations", col)
    for col in ("result", "request_correlation_id"):
        op.drop_column("payroll_audit_logs", col)
    op.drop_column("salary_structures", "ctc_calculation_mode")
    for col in (
        "overtime_holiday_enabled",
        "overtime_weekend_enabled",
        "payment_approval_required",
        "allow_reopen_finalized_payroll",
        "hourly_salary_basis",
        "rounding_policy",
        "cash_payment_warning_threshold_paise",
    ):
        op.drop_column("statutory_compliance_configs", col)
