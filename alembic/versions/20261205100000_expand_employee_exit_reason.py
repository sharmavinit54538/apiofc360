"""Expand employee exit reason for complete settlement context.

Revision ID: 20261205100000
Revises: 20261204150000
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20261205100000"
down_revision = "20261204150000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("employee_exits"):
        return

    columns = {column["name"]: column for column in inspector.get_columns("employee_exits")}
    reason = columns.get("reason")
    if reason is None or getattr(reason["type"], "length", None) == 500:
        return
    if getattr(reason["type"], "length", None) != 100:
        raise RuntimeError(
            "employee_exits.reason has an unexpected type; refusing an unreviewed schema change"
        )
    op.alter_column(
        "employee_exits",
        "reason",
        existing_type=sa.String(length=100),
        type_=sa.String(length=500),
        existing_nullable=False,
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("employee_exits"):
        return
    columns = {column["name"]: column for column in inspector.get_columns("employee_exits")}
    reason = columns.get("reason")
    if reason is None or getattr(reason["type"], "length", None) == 100:
        return
    if getattr(reason["type"], "length", None) != 500:
        raise RuntimeError(
            "employee_exits.reason has an unexpected type; refusing an unreviewed downgrade"
        )
    too_long = bind.execute(
        sa.text("SELECT 1 FROM employee_exits WHERE length(reason) > 100 LIMIT 1")
    ).first()
    if too_long:
        raise RuntimeError(
            "Cannot downgrade employee_exits.reason: values exceed 100 characters; data is preserved"
        )
    op.alter_column(
        "employee_exits",
        "reason",
        existing_type=sa.String(length=500),
        type_=sa.String(length=100),
        existing_nullable=False,
    )
