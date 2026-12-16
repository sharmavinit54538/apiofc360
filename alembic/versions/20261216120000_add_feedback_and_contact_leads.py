"""Add platform-level feedback and contact_leads tables.

Revision ID: 20261216120000
Revises: 20261216100000
Create Date: 2026-12-16 12:00:00.000000
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

_ALEMBIC_DIR = str(Path(__file__).resolve().parents[1])
if _ALEMBIC_DIR not in sys.path:
    sys.path.insert(0, _ALEMBIC_DIR)

from helpers import safe_create_index, safe_drop_index, safe_drop_table, table_exists  # noqa: E402

revision: str = "20261216120000"
down_revision: Union[str, None] = "20261216100000"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()

    if not table_exists("feedback", bind=bind):
        op.create_table(
            "feedback",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("email", sa.String(length=255), nullable=False),
            sa.Column("company", sa.String(length=150), nullable=True),
            sa.Column("rating", sa.Integer(), nullable=False),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("publish_consent", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("source", sa.String(length=32), nullable=False, server_default=sa.text("'website'")),
            sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'new'")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("reviewed_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.CheckConstraint("rating >= 1 AND rating <= 5", name="ck_feedback_rating_range"),
            sa.CheckConstraint("source IN ('website', 'app')", name="ck_feedback_source_valid"),
            sa.CheckConstraint("status IN ('new', 'approved', 'rejected')", name="ck_feedback_status_valid"),
            sa.ForeignKeyConstraint(
                ["reviewed_by"],
                ["users.id"],
                name="fk_feedback_reviewed_by_users",
                ondelete="SET NULL",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_feedback"),
        )
    safe_create_index(
        "ix_feedback_status_consent_created",
        "feedback",
        ["status", "publish_consent", "created_at"],
    )
    safe_create_index("ix_feedback_created_at", "feedback", ["created_at"])

    if not table_exists("contact_leads", bind=bind):
        op.create_table(
            "contact_leads",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("email", sa.String(length=255), nullable=False),
            sa.Column("company", sa.String(length=150), nullable=True),
            sa.Column("team_size", sa.String(length=50), nullable=True),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'new'")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_contact_leads"),
        )
    safe_create_index("ix_contact_leads_created_at", "contact_leads", ["created_at"])
    safe_create_index("ix_contact_leads_status", "contact_leads", ["status"])


def downgrade() -> None:
    safe_drop_index("ix_contact_leads_status", "contact_leads")
    safe_drop_index("ix_contact_leads_created_at", "contact_leads")
    safe_drop_table("contact_leads")

    safe_drop_index("ix_feedback_created_at", "feedback")
    safe_drop_index("ix_feedback_status_consent_created", "feedback")
    safe_drop_table("feedback")
