"""Match attendance status capacity to approved leave type capacity.

Revision ID: 20261205110000
Revises: 20261205100000
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "20261205110000"
down_revision = "20261205100000"
branch_labels = None
depends_on = None


def _status_length() -> int:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("attendances"):
        raise RuntimeError("attendances table is missing; refusing status migration")
    columns = {column["name"]: column for column in inspector.get_columns("attendances")}
    if "status" not in columns:
        raise RuntimeError("attendances.status is missing; refusing status migration")
    length = getattr(columns["status"]["type"], "length", None)
    if length not in (20, 50):
        raise RuntimeError("attendances.status has an unexpected type or length")
    return length


def upgrade() -> None:
    if _status_length() == 50:
        return
    op.alter_column(
        "attendances", "status", existing_type=sa.String(20),
        type_=sa.String(50), existing_nullable=False,
        existing_server_default=sa.text("'Present'"),
    )


def downgrade() -> None:
    if _status_length() == 20:
        return
    if op.get_bind().execute(sa.text("SELECT 1 FROM attendances WHERE length(status) > 20 LIMIT 1")).first():
        raise RuntimeError("Cannot shrink attendances.status while values exceed 20 characters")
    op.alter_column(
        "attendances", "status", existing_type=sa.String(50),
        type_=sa.String(20), existing_nullable=False,
        existing_server_default=sa.text("'Present'"),
    )
