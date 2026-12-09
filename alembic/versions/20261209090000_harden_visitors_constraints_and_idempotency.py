"""Harden visitors constraints, server default, and idempotency table.

Revision ID: 20261209090000
Revises: 20261208110000
Create Date: 2026-12-09 09:00:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261209110000"
down_revision = "20261209100000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint("uq_employees_company_id_id", "employees", ["company_id", "id"])

    op.execute(
        """
        DO $$
        DECLARE
            fk_name text;
        BEGIN
            SELECT tc.constraint_name INTO fk_name
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu
              ON tc.constraint_name = kcu.constraint_name
             AND tc.table_schema = kcu.table_schema
            WHERE tc.table_name = 'visitors'
              AND tc.constraint_type = 'FOREIGN KEY'
              AND kcu.column_name = 'host_employee_id'
            LIMIT 1;
            IF fk_name IS NOT NULL THEN
                EXECUTE format('ALTER TABLE visitors DROP CONSTRAINT %I', fk_name);
            END IF;
        END $$;
        """
    )
    op.create_foreign_key(
        "visitors_host_employee_id_fkey",
        "visitors",
        "employees",
        ["host_employee_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_visitors_company_host_employee",
        "visitors",
        "employees",
        ["company_id", "host_employee_id"],
        ["company_id", "id"],
        ondelete="RESTRICT",
    )

    op.alter_column(
        "visitors",
        "status",
        existing_type=sa.String(length=30),
        nullable=False,
        server_default=sa.text("'scheduled'"),
    )

    op.create_check_constraint(
        "ck_visitors_status_valid",
        "visitors",
        "status IN ('scheduled', 'checked_in', 'checked_out', 'cancelled')",
    )
    op.create_check_constraint(
        "ck_visitors_checked_in_ts",
        "visitors",
        "(status != 'checked_in' OR checked_in_at IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_visitors_checked_out_ts",
        "visitors",
        "(status != 'checked_out' OR (checked_in_at IS NOT NULL AND checked_out_at IS NOT NULL AND checked_out_at >= checked_in_at))",
    )
    op.create_check_constraint(
        "ck_visitors_scheduled_cancelled_ts",
        "visitors",
        "(status NOT IN ('scheduled', 'cancelled') OR checked_out_at IS NULL)",
    )

    op.create_table(
        "visitor_idempotency_keys",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("requester_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("visitor_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("visitors.id", ondelete="CASCADE"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("company_id", "requester_id", "idempotency_key", name="uq_visitor_idempotency_tenant_user_key"),
    )
    op.create_index("ix_visitor_idempotency_created_at", "visitor_idempotency_keys", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_visitor_idempotency_created_at", table_name="visitor_idempotency_keys")
    op.drop_table("visitor_idempotency_keys")

    op.drop_constraint("ck_visitors_scheduled_cancelled_ts", "visitors", type_="check")
    op.drop_constraint("ck_visitors_checked_out_ts", "visitors", type_="check")
    op.drop_constraint("ck_visitors_checked_in_ts", "visitors", type_="check")
    op.drop_constraint("ck_visitors_status_valid", "visitors", type_="check")

    op.alter_column(
        "visitors",
        "status",
        existing_type=sa.String(length=30),
        nullable=False,
        server_default=None,
    )

    op.drop_constraint("fk_visitors_company_host_employee", "visitors", type_="foreignkey")
    op.drop_constraint("visitors_host_employee_id_fkey", "visitors", type_="foreignkey")
    op.create_foreign_key(
        "visitors_host_employee_id_fkey",
        "visitors",
        "employees",
        ["host_employee_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_constraint("uq_employees_company_id_id", "employees", type_="unique")
