"""Harden announcements module with categories, multi-audience, scheduling, attachments, acknowledgments, unique read receipts, and immutable audit logs.

Revision ID: c9d2e3f4a5b6
Revises: c9d1e2f3a4b5
Create Date: 2026-12-04 18:30:00.000000
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

_ALEMBIC_DIR = str(Path(__file__).resolve().parents[1])
if _ALEMBIC_DIR not in sys.path:
    sys.path.insert(0, _ALEMBIC_DIR)

from helpers import (  # noqa: E402
    constraint_exists,
    safe_add_column,
    safe_create_foreign_key,
    safe_create_index,
    safe_create_table,
    safe_drop_column,
    safe_drop_constraint,
    safe_drop_index,
    safe_drop_table,
)

revision: str = "c9d2e3f4a5b6"
down_revision: Union[str, None] = "c9d1e2f3a4b5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()

    # 1. Configurable tenant-scoped announcement categories
    safe_create_table(
        "announcement_categories",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("name", sa.String(length=80), nullable=False),
            sa.Column("slug", sa.String(length=80), nullable=False),
            sa.Column("description", sa.String(length=255), nullable=True),
            sa.Column("color", sa.String(length=30), nullable=True),
            sa.Column("is_system", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_announcement_categories_company_id_companies", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], name="fk_announcement_categories_created_by_users", ondelete="SET NULL"),
            sa.UniqueConstraint("company_id", "slug", name="uq_announcement_categories_company_slug"),
            sa.UniqueConstraint("company_id", "name", name="uq_announcement_categories_company_name"),
        ],
    )
    safe_create_index(
        "ix_announcement_categories_company_active",
        "announcement_categories",
        ["company_id", "is_active"],
    )

    # 2. Announcements extensions
    safe_add_column("announcements", sa.Column("summary", sa.Text(), nullable=True))
    safe_add_column("announcements", sa.Column("category_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("announcements", sa.Column("target_departments", postgresql.JSONB(), nullable=True))
    safe_add_column("announcements", sa.Column("target_branches", postgresql.JSONB(), nullable=True))
    safe_add_column("announcements", sa.Column("target_designations", postgresql.JSONB(), nullable=True))
    safe_add_column("announcements", sa.Column("target_roles", postgresql.JSONB(), nullable=True))
    safe_add_column("announcements", sa.Column("target_teams", postgresql.JSONB(), nullable=True))
    safe_add_column("announcements", sa.Column("target_locations", postgresql.JSONB(), nullable=True))
    safe_add_column("announcements", sa.Column("audience_groups", postgresql.JSONB(), nullable=True))
    safe_add_column("announcements", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("announcements", sa.Column("published_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("announcements", sa.Column("pinned_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column(
        "announcements",
        sa.Column("require_acknowledgment", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    safe_add_column(
        "announcements",
        sa.Column("send_in_app_notification", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    safe_add_column("announcements", sa.Column("notification_dispatched_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("announcements", sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")))
    safe_add_column("announcements", sa.Column("eligible_recipient_count_snapshot", sa.Integer(), nullable=True))
    safe_add_column("announcements", sa.Column("eligible_recipient_ids_snapshot", postgresql.JSONB(), nullable=True))
    safe_add_column("announcements", sa.Column("scheduled_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("announcements", sa.Column("published_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("announcements", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("announcements", sa.Column("archived_by", postgresql.UUID(as_uuid=True), nullable=True))

    if not constraint_exists("announcements", "fk_announcements_category_id_announcement_categories", bind=bind):
        safe_create_foreign_key(
            "fk_announcements_category_id_announcement_categories",
            "announcements",
            "announcement_categories",
            ["category_id"],
            ["id"],
            ondelete="SET NULL",
        )
    if not constraint_exists("announcements", "fk_announcements_scheduled_by_users", bind=bind):
        safe_create_foreign_key(
            "fk_announcements_scheduled_by_users",
            "announcements",
            "users",
            ["scheduled_by"],
            ["id"],
            ondelete="SET NULL",
        )
    if not constraint_exists("announcements", "fk_announcements_published_by_users", bind=bind):
        safe_create_foreign_key(
            "fk_announcements_published_by_users",
            "announcements",
            "users",
            ["published_by"],
            ["id"],
            ondelete="SET NULL",
        )
    if not constraint_exists("announcements", "fk_announcements_archived_by_users", bind=bind):
        safe_create_foreign_key(
            "fk_announcements_archived_by_users",
            "announcements",
            "users",
            ["archived_by"],
            ["id"],
            ondelete="SET NULL",
        )

    safe_create_index(
        "ix_announcements_company_status_deleted",
        "announcements",
        ["company_id", "status", "is_deleted"],
    )
    safe_create_index(
        "ix_announcements_company_schedule",
        "announcements",
        ["company_id", "status", "publish_at", "expires_at"],
    )

    # 3. Announcement reads: tenant scoping + unique constraint without deleting existing records
    safe_add_column("announcement_reads", sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=True))
    if not constraint_exists("announcement_reads", "fk_announcement_reads_company_id_companies", bind=bind):
        safe_create_foreign_key(
            "fk_announcement_reads_company_id_companies",
            "announcement_reads",
            "companies",
            ["company_id"],
            ["id"],
            ondelete="CASCADE",
        )
    if bind.dialect.name == "postgresql":
        op.execute(
            sa.text(
                "UPDATE announcement_reads ar "
                "SET company_id = a.company_id "
                "FROM announcements a "
                "WHERE ar.announcement_id = a.id AND ar.company_id IS NULL"
            )
        )
        dup_count = bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM ("
                "  SELECT 1 FROM announcement_reads "
                "  WHERE company_id IS NOT NULL "
                "  GROUP BY company_id, announcement_id, user_id "
                "  HAVING COUNT(*) > 1"
                ") AS dups"
            )
        ).scalar() or 0
        if dup_count > 0:
            raise RuntimeError(
                f"Cannot create unique index uq_announcement_reads_company_ann_user: "
                f"{dup_count} duplicate (company_id, announcement_id, user_id) group(s) already exist. "
                "Resolve duplicates manually without data loss before retrying migration."
            )
    safe_create_index("ix_announcement_reads_ann_user", "announcement_reads", ["announcement_id", "user_id"])
    safe_create_index(
        "uq_announcement_reads_company_ann_user",
        "announcement_reads",
        ["company_id", "announcement_id", "user_id"],
        unique=True,
    )

    # 4. Mandatory acknowledgments
    safe_create_table(
        "announcement_acknowledgments",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("announcement_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("announcement_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("note", sa.String(length=500), nullable=True),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_announcement_ack_company_id_companies", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["announcement_id"], ["announcements.id"], name="fk_announcement_ack_ann_id_announcements", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_announcement_ack_user_id_users", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["employee_id"], ["employees.id"], name="fk_announcement_ack_emp_id_employees", ondelete="SET NULL"),
            sa.UniqueConstraint(
                "company_id",
                "announcement_id",
                "user_id",
                "announcement_version",
                name="uq_announcement_ack_company_ann_user_ver",
            ),
        ],
    )
    safe_create_index("ix_announcement_ack_company_ann", "announcement_acknowledgments", ["company_id", "announcement_id"])
    safe_create_index("ix_announcement_ack_company_user", "announcement_acknowledgments", ["company_id", "user_id"])

    # 5. Private attachments
    safe_create_table(
        "announcement_attachments",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("announcement_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("uploaded_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("original_filename", sa.String(length=255), nullable=False),
            sa.Column("stored_filename", sa.String(length=255), nullable=False),
            sa.Column("storage_path", sa.String(length=500), nullable=False),
            sa.Column("mime_type", sa.String(length=120), nullable=False),
            sa.Column("file_size", sa.Integer(), nullable=False),
            sa.Column("sha256_hash", sa.String(length=64), nullable=True),
            sa.Column("scan_status", sa.String(length=30), nullable=False, server_default=sa.text("'CLEAN'")),
            sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_announcement_att_company_id_companies", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["announcement_id"], ["announcements.id"], name="fk_announcement_att_ann_id_announcements", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["uploaded_by"], ["users.id"], name="fk_announcement_att_uploaded_by_users", ondelete="SET NULL"),
        ],
    )
    safe_create_index(
        "ix_announcement_attachments_company_ann",
        "announcement_attachments",
        ["company_id", "announcement_id", "is_deleted"],
    )

    # 6. Immutable audit log
    safe_create_table(
        "announcement_audit_logs",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("announcement_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("action", sa.String(length=50), nullable=False),
            sa.Column("previous_status", sa.String(length=30), nullable=True),
            sa.Column("updated_status", sa.String(length=30), nullable=True),
            sa.Column("changed_fields", postgresql.JSONB(), nullable=True),
            sa.Column("request_id", sa.String(length=100), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_announcement_audit_company_id_companies", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["announcement_id"], ["announcements.id"], name="fk_announcement_audit_ann_id_announcements", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], name="fk_announcement_audit_actor_users", ondelete="SET NULL"),
        ],
    )
    safe_create_index("ix_announcement_audit_logs_company_ann", "announcement_audit_logs", ["company_id", "announcement_id"])
    safe_create_index("ix_announcement_audit_logs_company_created", "announcement_audit_logs", ["company_id", "created_at"])

    # 7. Manager team-announcement permission flag
    safe_add_column(
        "managers",
        sa.Column("can_manage_announcements", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    safe_drop_column("managers", "can_manage_announcements")

    safe_drop_index("ix_announcement_audit_logs_company_created", "announcement_audit_logs")
    safe_drop_index("ix_announcement_audit_logs_company_ann", "announcement_audit_logs")
    safe_drop_table("announcement_audit_logs")

    safe_drop_index("ix_announcement_attachments_company_ann", "announcement_attachments")
    safe_drop_table("announcement_attachments")

    safe_drop_index("ix_announcement_ack_company_user", "announcement_acknowledgments")
    safe_drop_index("ix_announcement_ack_company_ann", "announcement_acknowledgments")
    safe_drop_table("announcement_acknowledgments")

    safe_drop_index("uq_announcement_reads_company_ann_user", "announcement_reads")
    safe_drop_index("ix_announcement_reads_ann_user", "announcement_reads")
    safe_drop_constraint("fk_announcement_reads_company_id_companies", "announcement_reads", "foreignkey")
    safe_drop_column("announcement_reads", "company_id")

    safe_drop_index("ix_announcements_company_schedule", "announcements")
    safe_drop_index("ix_announcements_company_status_deleted", "announcements")
    safe_drop_constraint("fk_announcements_archived_by_users", "announcements", "foreignkey")
    safe_drop_constraint("fk_announcements_published_by_users", "announcements", "foreignkey")
    safe_drop_constraint("fk_announcements_scheduled_by_users", "announcements", "foreignkey")
    safe_drop_constraint("fk_announcements_category_id_announcement_categories", "announcements", "foreignkey")

    for col in (
        "archived_by",
        "archived_at",
        "published_by",
        "scheduled_by",
        "eligible_recipient_ids_snapshot",
        "eligible_recipient_count_snapshot",
        "version",
        "notification_dispatched_at",
        "send_in_app_notification",
        "require_acknowledgment",
        "pinned_at",
        "published_at",
        "expires_at",
        "audience_groups",
        "target_locations",
        "target_teams",
        "target_roles",
        "target_designations",
        "target_branches",
        "target_departments",
        "category_id",
        "summary",
    ):
        safe_drop_column("announcements", col)

    safe_drop_index("ix_announcement_categories_company_active", "announcement_categories")
    safe_drop_table("announcement_categories")
