"""remediate payroll lifecycle, rbac roles, payment ledger, exceptions, and indexes

Revision ID: 20261204120000
Revises: 20261204100000, c9d2e3f4a5b6
Create Date: 2026-12-04 12:00:00.000000

Merges both active heads (20261204100000, c9d2e3f4a5b6) and applies the
non-destructive, idempotent, reversible schema remediation for P-01..P-12:
- PostgreSQL `user_role` enum values: org_owner, payroll_admin, finance_admin
- Statutory attendance enforcement flag (`require_attendance_for_payroll`) and clean server defaults
- Calculation snapshots (`attendance_snapshot`, `applied_inputs_snapshot`, `compensation_snapshot`)
- Effective-dated compensation versioning (`effective_to`, `version_number`, `revision_id`)
- Revision creator audit column (`compensation_revisions.created_by`)
- Full & Final settlement breakup, review, and verified payment columns + FKs
- Immutable `payroll_payment_transactions` ledger & partial unique idempotency/UTR constraints
- Persistent `payroll_validation_exceptions` table for run exception queues
- Composite payroll performance indexes
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# Ensure alembic directory is importable for idempotent migration helpers
_ALEMBIC_DIR = str(Path(__file__).resolve().parents[1])
if _ALEMBIC_DIR not in sys.path:
    sys.path.insert(0, _ALEMBIC_DIR)

from helpers import (  # noqa: E402
    column_exists,
    constraint_exists,
    safe_add_column,
    safe_create_foreign_key,
    safe_create_index,
    safe_drop_column,
    safe_drop_constraint,
    safe_drop_index,
    safe_drop_table,
    table_exists,
)

# revision identifiers, used by Alembic.
revision: str = "20261204120000"
down_revision: Union[str, tuple[str, ...], None] = ("20261204100000", "c9d2e3f4a5b6")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ensure_fk(
    constraint_name: str,
    source_table: str,
    referent_table: str,
    local_cols: list[str],
    remote_cols: list[str],
    ondelete: str | None = None,
    bind=None,
) -> None:
    if not constraint_exists(source_table, constraint_name, bind=bind):
        safe_create_foreign_key(
            constraint_name,
            source_table,
            referent_table,
            local_cols,
            remote_cols,
            ondelete=ondelete,
        )


def upgrade() -> None:
    bind = op.get_bind()

    # 1. Add granular payroll roles to PostgreSQL user_role enum
    if bind.dialect.name == "postgresql":
        ctx = op.get_context()
        if getattr(ctx, "_transaction", None) is not None:
            with ctx.autocommit_block():
                for role_val in ("org_owner", "payroll_admin", "finance_admin"):
                    op.execute(sa.text(f"ALTER TYPE user_role ADD VALUE IF NOT EXISTS '{role_val}'"))
        else:
            for role_val in ("org_owner", "payroll_admin", "finance_admin"):
                op.execute(sa.text(f"ALTER TYPE user_role ADD VALUE IF NOT EXISTS '{role_val}'"))

    # 2. Statutory compliance config remediation
    safe_add_column(
        "statutory_compliance_configs",
        sa.Column(
            "require_attendance_for_payroll",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    if bind.dialect.name == "postgresql":
        for col_name, col_len in (("company_name", 100), ("bank_name", 100), ("bank_ifsc", 20)):
            if column_exists("statutory_compliance_configs", col_name, bind=bind):
                op.alter_column(
                    "statutory_compliance_configs",
                    col_name,
                    existing_type=sa.String(col_len),
                    existing_nullable=False,
                    server_default=sa.text("''"),
                )

    # 3. PayrollRunEmployee calculation & snapshot traceability
    for col in (
        sa.Column("attendance_snapshot", sa.JSON(), nullable=True),
        sa.Column("applied_inputs_snapshot", sa.JSON(), nullable=True),
        sa.Column("compensation_snapshot", sa.JSON(), nullable=True),
    ):
        safe_add_column("payroll_run_employees", col)

    # 4. Compensation effective-dated versioning
    for col in (
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("version_number", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("revision_id", postgresql.UUID(as_uuid=True), nullable=True),
    ):
        safe_add_column("compensations", col)
    safe_create_index(
        "ix_compensations_company_emp_eff",
        "compensations",
        ["company_id", "employee_id", "effective_date"],
    )

    # 5. CompensationRevision creator attribution
    safe_add_column(
        "compensation_revisions",
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
    )
    _ensure_fk(
        "fk_compensation_revisions_created_by_users",
        "compensation_revisions",
        "users",
        ["created_by"],
        ["id"],
        ondelete="SET NULL",
        bind=bind,
    )

    # 6. FullAndFinalSettlement financial totals, maker-checker, & payment confirmation fields
    for col in (
        sa.Column("gross_earnings_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("total_deductions_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("paid_amount_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("payment_status", sa.String(30), nullable=False, server_default=sa.text("'UNPAID'")),
        sa.Column("payment_reference", sa.String(150), nullable=True),
        sa.Column("payment_utr", sa.String(150), nullable=True),
        sa.Column("payment_evidence", sa.Text(), nullable=True),
        sa.Column("payment_date", sa.Date(), nullable=True),
        sa.Column("reviewed_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("payment_initiated_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("payment_initiated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("payment_confirmed_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("payment_confirmed_at", sa.DateTime(timezone=True), nullable=True),
    ):
        safe_add_column("full_and_final_settlements", col)

    for fk_name, col_name in (
        ("fk_full_and_final_settlements_reviewed_by_users", "reviewed_by"),
        ("fk_full_and_final_settlements_payment_initiated_by_users", "payment_initiated_by"),
        ("fk_full_and_final_settlements_payment_confirmed_by_users", "payment_confirmed_by"),
    ):
        _ensure_fk(
            fk_name,
            "full_and_final_settlements",
            "users",
            [col_name],
            ["id"],
            ondelete="SET NULL",
            bind=bind,
        )
    safe_create_index("ix_fnf_company_status", "full_and_final_settlements", ["company_id", "status"])

    # 7. Immutable PayrollPaymentTransaction audit & idempotency ledger
    if not table_exists("payroll_payment_transactions", bind=bind):
        op.create_table(
            "payroll_payment_transactions",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("entity_type", sa.String(40), nullable=False),
            sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("payslip_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("fnf_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("payment_batch_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("bank_account_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("payment_mode", sa.String(30), nullable=False),
            sa.Column("idempotency_key", sa.String(150), nullable=True),
            sa.Column("expected_amount_paise", sa.BigInteger(), nullable=False),
            sa.Column("paid_amount_paise", sa.BigInteger(), nullable=False),
            sa.Column("transaction_reference", sa.String(150), nullable=True),
            sa.Column("utr_number", sa.String(150), nullable=True),
            sa.Column("evidence_url", sa.String(500), nullable=True),
            sa.Column("evidence_notes", sa.Text(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default=sa.text("'PAYMENT_PENDING'")),
            sa.Column("failure_reason", sa.Text(), nullable=True),
            sa.Column("attempt_number", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("is_immutable", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("initiated_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("initiated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("reconciled_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("payment_date", sa.Date(), nullable=True),
            sa.Column("metadata_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_ppt_company_id_companies", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["run_id"], ["payroll_runs.id"], name="fk_ppt_run_id_payroll_runs", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["payslip_id"], ["payslips.id"], name="fk_ppt_payslip_id_payslips", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["fnf_id"], ["full_and_final_settlements.id"], name="fk_ppt_fnf_id_fnf", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["employee_id"], ["employees.id"], name="fk_ppt_employee_id_employees", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["payment_batch_id"], ["payment_batches.id"], name="fk_ppt_batch_id_payment_batches", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["initiated_by"], ["users.id"], name="fk_ppt_initiated_by_users", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["reconciled_by"], ["users.id"], name="fk_ppt_reconciled_by_users", ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id", name="pk_payroll_payment_transactions"),
        )
    safe_create_index("ix_ppt_company_run", "payroll_payment_transactions", ["company_id", "run_id"])
    safe_create_index("ix_ppt_company_fnf", "payroll_payment_transactions", ["company_id", "fnf_id"])
    safe_create_index("ix_ppt_company_employee", "payroll_payment_transactions", ["company_id", "employee_id"])
    safe_create_index("ix_ppt_company_status", "payroll_payment_transactions", ["company_id", "status"])
    safe_create_index(
        "uq_ppt_company_idempotency_key",
        "payroll_payment_transactions",
        ["company_id", "idempotency_key"],
        unique=True,
        postgresql_where="idempotency_key IS NOT NULL",
    )
    safe_create_index(
        "uq_ppt_company_tx_ref",
        "payroll_payment_transactions",
        ["company_id", "transaction_reference"],
        unique=True,
        postgresql_where="transaction_reference IS NOT NULL AND status IN ('VERIFIED', 'PAID')",
    )

    # 8. PayrollValidationException table for review/exception resolution queue
    if not table_exists("payroll_validation_exceptions", bind=bind):
        op.create_table(
            "payroll_validation_exceptions",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("period_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("code", sa.String(60), nullable=False),
            sa.Column("severity", sa.String(30), nullable=False),
            sa.Column("category", sa.String(50), nullable=False),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("details_json", sa.JSON(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default=sa.text("'OPEN'")),
            sa.Column("resolved_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("resolution_note", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_payroll_validation_exceptions_company_id_companies", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["run_id"], ["payroll_runs.id"], name="fk_payroll_validation_exceptions_run_id_payroll_runs", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["period_id"], ["payroll_periods.id"], name="fk_payroll_validation_exceptions_period_id_payroll_periods", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["employee_id"], ["employees.id"], name="fk_payroll_validation_exceptions_employee_id_employees", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["resolved_by"], ["users.id"], name="fk_payroll_validation_exceptions_resolved_by_users", ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id", name="pk_payroll_validation_exceptions"),
        )
    safe_create_index("ix_pve_company_run", "payroll_validation_exceptions", ["company_id", "run_id"])
    safe_create_index("ix_pve_company_severity_status", "payroll_validation_exceptions", ["company_id", "severity", "status"])
    safe_create_index("ix_pve_employee", "payroll_validation_exceptions", ["employee_id"])

    # 9. Composite performance indexes (P-12)
    safe_create_index("ix_payroll_runs_company_period", "payroll_runs", ["company_id", "period_year", "period_month"])
    safe_create_index("ix_payroll_runs_company_status", "payroll_runs", ["company_id", "status"])
    safe_create_index("ix_payslips_company_run_payment", "payslips", ["company_id", "payroll_run_id", "payment_status"])
    safe_create_index("ix_variable_inputs_company_period_status", "variable_inputs", ["company_id", "period_id", "status"])


def downgrade() -> None:
    # 9. Drop composite payroll performance indexes
    safe_drop_index("ix_variable_inputs_company_period_status", "variable_inputs")
    safe_drop_index("ix_payslips_company_run_payment", "payslips")
    safe_drop_index("ix_payroll_runs_company_status", "payroll_runs")
    safe_drop_index("ix_payroll_runs_company_period", "payroll_runs")

    # 8. Drop payroll_validation_exceptions
    safe_drop_index("ix_pve_employee", "payroll_validation_exceptions")
    safe_drop_index("ix_pve_company_severity_status", "payroll_validation_exceptions")
    safe_drop_index("ix_pve_company_run", "payroll_validation_exceptions")
    safe_drop_table("payroll_validation_exceptions")

    # 7. Drop payroll_payment_transactions
    safe_drop_index("uq_ppt_company_tx_ref", "payroll_payment_transactions")
    safe_drop_index("uq_ppt_company_idempotency_key", "payroll_payment_transactions")
    safe_drop_index("ix_ppt_company_status", "payroll_payment_transactions")
    safe_drop_index("ix_ppt_company_employee", "payroll_payment_transactions")
    safe_drop_index("ix_ppt_company_fnf", "payroll_payment_transactions")
    safe_drop_index("ix_ppt_company_run", "payroll_payment_transactions")
    safe_drop_table("payroll_payment_transactions")

    # 6. Drop FullAndFinalSettlement columns & FKs
    safe_drop_index("ix_fnf_company_status", "full_and_final_settlements")
    for fk_name in (
        "fk_full_and_final_settlements_payment_confirmed_by_users",
        "fk_full_and_final_settlements_payment_initiated_by_users",
        "fk_full_and_final_settlements_reviewed_by_users",
    ):
        safe_drop_constraint(fk_name, "full_and_final_settlements", type_="foreignkey")
    for col_name in (
        "payment_confirmed_at",
        "payment_confirmed_by",
        "payment_initiated_at",
        "payment_initiated_by",
        "reviewed_at",
        "reviewed_by",
        "payment_date",
        "payment_evidence",
        "payment_utr",
        "payment_reference",
        "payment_status",
        "paid_amount_paise",
        "total_deductions_paise",
        "gross_earnings_paise",
    ):
        safe_drop_column("full_and_final_settlements", col_name)

    # 5. Drop CompensationRevision.created_by
    safe_drop_constraint("fk_compensation_revisions_created_by_users", "compensation_revisions", type_="foreignkey")
    safe_drop_column("compensation_revisions", "created_by")

    # 4. Drop Compensation versioning columns & index
    safe_drop_index("ix_compensations_company_emp_eff", "compensations")
    for col_name in ("revision_id", "version_number", "effective_to"):
        safe_drop_column("compensations", col_name)

    # 3. Drop PayrollRunEmployee snapshot columns
    for col_name in ("compensation_snapshot", "applied_inputs_snapshot", "attendance_snapshot"):
        safe_drop_column("payroll_run_employees", col_name)

    # 2. Drop StatutoryComplianceConfig column
    safe_drop_column("statutory_compliance_configs", "require_attendance_for_payroll")

    # 1. PostgreSQL does not support dropping individual values from an ENUM type in-place
    # without recreating the type; org_owner/payroll_admin/finance_admin labels remain safely non-destructive.
