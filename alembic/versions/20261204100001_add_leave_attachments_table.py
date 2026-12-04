"""Add leave_attachments table."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261204100001"
down_revision = "20261204100000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "leave_attachments",
        sa.Column("id", sa.UUID(as_uuid=True), primary_key=True, default=sa.text("gen_random_uuid()")),
        sa.Column("leave_request_id", sa.UUID(as_uuid=True), sa.ForeignKey("leave_requests.id", ondelete="CASCADE"), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column("mime_type", sa.String(100), nullable=False),
        sa.Column("file_size", sa.Integer(), nullable=False),
        sa.Column("file_path", sa.String(500), nullable=False),
        sa.Column("uploaded_by_id", sa.UUID(as_uuid=True), sa.ForeignKey("employees.id", ondelete="SET NULL"), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("is_medical", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_leave_attachments_leave_request", "leave_attachments", ["leave_request_id"])
    op.create_index("ix_leave_attachments_uploaded_by", "leave_attachments", ["uploaded_by_id"])


def downgrade() -> None:
    op.drop_index("ix_leave_attachments_uploaded_by", table_name="leave_attachments")
    op.drop_index("ix_leave_attachments_leave_request", table_name="leave_attachments")
    op.drop_table("leave_attachments")
