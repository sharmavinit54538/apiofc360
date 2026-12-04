"""Add attendance shift snapshots, verification challenges, and idempotency ledger.

Revision ID: 20261204150000
Revises: 20261204140000
Create Date: 2026-12-04 21:35:00.000000
"""

from __future__ import annotations

from typing import Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261204150000"
down_revision: Union[str, None] = "20261204140000"
branch_labels = None
depends_on = None


def _has_table(table_name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return table_name in inspector.get_table_names()


def _has_column(table_name: str, column_name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    if table_name not in inspector.get_table_names():
        return False
    return column_name in {col["name"] for col in inspector.get_columns(table_name)}


def _has_index(table_name: str, index_name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    if table_name not in inspector.get_table_names():
        return False
    return index_name in {idx["name"] for idx in inspector.get_indexes(table_name)}


def upgrade() -> None:
    # A18: Explicit shift snapshot fields on attendances to avoid checkout fallback using actual break duration
    if _has_table("attendances"):
        if not _has_column("attendances", "scheduled_break_minutes"):
            op.add_column(
                "attendances",
                sa.Column("scheduled_break_minutes", sa.Integer(), nullable=True),
            )
        if not _has_column("attendances", "scheduled_net_hours"):
            op.add_column(
                "attendances",
                sa.Column("scheduled_net_hours", sa.Float(), nullable=True),
            )

    # A14: Single-use server-issued verification challenges scoped by tenant, user, employee & operation
    if not _has_table("attendance_verification_challenges"):
        op.create_table(
            "attendance_verification_challenges",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column(
                "company_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("companies.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "user_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "employee_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("employees.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("operation", sa.String(length=32), nullable=False),
            sa.Column("token_hash", sa.String(length=64), nullable=False),
            sa.Column("nonce", sa.String(length=64), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "attendance_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("attendances.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("request_ip", sa.String(length=45), nullable=True),
            sa.Column("user_agent", sa.String(length=255), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
            sa.UniqueConstraint("token_hash", name="uq_att_challenge_token_hash"),
        )
    if not _has_index("attendance_verification_challenges", "ix_att_challenge_scope"):
        op.create_index(
            "ix_att_challenge_scope",
            "attendance_verification_challenges",
            ["company_id", "employee_id", "operation", "expires_at"],
            unique=False,
        )

    # A21: Durable PostgreSQL idempotency ledger scoped by tenant, employee, operation, and key
    if not _has_table("attendance_idempotency_records"):
        op.create_table(
            "attendance_idempotency_records",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column(
                "company_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("companies.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "employee_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("employees.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("operation", sa.String(length=32), nullable=False),
            sa.Column("idempotency_key", sa.String(length=128), nullable=False),
            sa.Column("request_hash", sa.String(length=64), nullable=False),
            sa.Column(
                "status",
                sa.String(length=20),
                nullable=False,
                server_default=sa.text("'PROCESSING'"),
            ),
            sa.Column("attendance_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column(
                "status_code",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("200"),
            ),
            sa.Column("response_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint(
                "company_id",
                "employee_id",
                "operation",
                "idempotency_key",
                name="uq_att_idempotency_scope_key",
            ),
        )
    if not _has_index("attendance_idempotency_records", "ix_att_idempotency_expires"):
        op.create_index(
            "ix_att_idempotency_expires",
            "attendance_idempotency_records",
            ["expires_at"],
            unique=False,
        )


def downgrade() -> None:
    if _has_table("attendance_idempotency_records"):
        if _has_index("attendance_idempotency_records", "ix_att_idempotency_expires"):
            op.drop_index("ix_att_idempotency_expires", table_name="attendance_idempotency_records")
        op.drop_table("attendance_idempotency_records")

    if _has_table("attendance_verification_challenges"):
        if _has_index("attendance_verification_challenges", "ix_att_challenge_scope"):
            op.drop_index("ix_att_challenge_scope", table_name="attendance_verification_challenges")
        op.drop_table("attendance_verification_challenges")

    if _has_table("attendances"):
        if _has_column("attendances", "scheduled_net_hours"):
            op.drop_column("attendances", "scheduled_net_hours")
        if _has_column("attendances", "scheduled_break_minutes"):
            op.drop_column("attendances", "scheduled_break_minutes")
