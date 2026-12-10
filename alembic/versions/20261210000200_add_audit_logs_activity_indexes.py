"""Add composite indexes on audit_logs for activity feed performance.

Revision ID: 20261210000200
Revises: 20261210000100
Create Date: 2026-12-10 00:02:00.000000

"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "20261210000200"
down_revision = "20261210000100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_audit_logs_company_created_id",
        "audit_logs",
        ["company_id", sa.text("created_at DESC"), sa.text("id DESC")],
        if_not_exists=True,
    )
    op.create_index(
        "ix_audit_logs_company_action_created",
        "audit_logs",
        ["company_id", "action", sa.text("created_at DESC")],
        if_not_exists=True,
    )
    op.create_index(
        "ix_audit_logs_entity_id",
        "audit_logs",
        ["entity_id"],
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_audit_logs_entity_id", table_name="audit_logs", if_exists=True)
    op.drop_index("ix_audit_logs_company_action_created", table_name="audit_logs", if_exists=True)
    op.drop_index("ix_audit_logs_company_created_id", table_name="audit_logs", if_exists=True)
