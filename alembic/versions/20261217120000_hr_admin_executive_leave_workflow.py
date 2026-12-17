"""Add HR Admin to Executive leave approval workflow routing and audit schema.

Revision ID: 20261217120000
Revises: 20261216120000
Create Date: 2026-12-17 07:05:00.000000

Backward-compatible, additive-only migration:
- Adds nullable applicant_role and assigned_approver_id columns + indexes on leave_requests
- Adds nullable audit metadata columns on leave_review_events
- Creates leave_approver_reassignments table to persist Reporting Executive reassignment history
- Never deletes or mutates existing production records
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261217120000"
down_revision: Union[str, None] = "20261216120000"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _cols(insp: sa.Inspector, table: str) -> set[str]:
    return {c["name"] for c in insp.get_columns(table)}


def _idxs(insp: sa.Inspector, table: str) -> set[str]:
    return {i["name"] for i in insp.get_indexes(table) if i.get("name")}


def _fks(insp: sa.Inspector, table: str) -> set[str]:
    return {fk["name"] for fk in insp.get_foreign_keys(table) if fk.get("name")}


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "leave_requests" in tables:
        lr_cols = _cols(insp, "leave_requests")
        if "applicant_role" not in lr_cols:
            op.add_column("leave_requests", sa.Column("applicant_role", sa.String(length=50), nullable=True))
        if "assigned_approver_id" not in lr_cols:
            op.add_column(
                "leave_requests",
                sa.Column("assigned_approver_id", postgresql.UUID(as_uuid=True), nullable=True),
            )
            insp = sa.inspect(bind)
        lr_fks = _fks(insp, "leave_requests")
        if "fk_leave_requests_assigned_approver_id" not in lr_fks:
            op.create_foreign_key(
                "fk_leave_requests_assigned_approver_id",
                "leave_requests",
                "employees",
                ["assigned_approver_id"],
                ["id"],
                ondelete="SET NULL",
            )
        lr_idxs = _idxs(insp, "leave_requests")
        if "ix_leave_requests_assigned_approver_status" not in lr_idxs:
            op.create_index(
                "ix_leave_requests_assigned_approver_status",
                "leave_requests",
                ["assigned_approver_id", "status"],
            )
        if "ix_leave_requests_applicant_role_status" not in lr_idxs:
            op.create_index(
                "ix_leave_requests_applicant_role_status",
                "leave_requests",
                ["applicant_role", "status"],
            )

    if "leave_review_events" in tables:
        lre_cols = _cols(insp, "leave_review_events")
        additions = [
            ("applicant_id", sa.Column("applicant_id", postgresql.UUID(as_uuid=True), nullable=True)),
            ("applicant_role", sa.Column("applicant_role", sa.String(length=50), nullable=True)),
            ("assigned_executive_id", sa.Column("assigned_executive_id", postgresql.UUID(as_uuid=True), nullable=True)),
            ("reviewer_role", sa.Column("reviewer_role", sa.String(length=50), nullable=True)),
            ("previous_status", sa.Column("previous_status", sa.String(length=30), nullable=True)),
            ("new_status", sa.Column("new_status", sa.String(length=30), nullable=True)),
        ]
        for col_name, col_def in additions:
            if col_name not in lre_cols:
                op.add_column("leave_review_events", col_def)
        insp = sa.inspect(bind)
        lre_fks = _fks(insp, "leave_review_events")
        if "fk_leave_review_events_applicant_id" not in lre_fks:
            op.create_foreign_key(
                "fk_leave_review_events_applicant_id",
                "leave_review_events",
                "employees",
                ["applicant_id"],
                ["id"],
                ondelete="SET NULL",
            )
        if "fk_leave_review_events_assigned_executive_id" not in lre_fks:
            op.create_foreign_key(
                "fk_leave_review_events_assigned_executive_id",
                "leave_review_events",
                "employees",
                ["assigned_executive_id"],
                ["id"],
                ondelete="SET NULL",
            )

    if "leave_approver_reassignments" not in tables:
        op.create_table(
            "leave_approver_reassignments",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("leave_request_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("applicant_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("applicant_role", sa.String(length=50), nullable=False),
            sa.Column("previous_executive_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("new_executive_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("changed_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["leave_request_id"], ["leave_requests.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["applicant_id"], ["employees.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["previous_executive_id"], ["employees.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["new_executive_id"], ["employees.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["changed_by_user_id"], ["users.id"], ondelete="SET NULL"),
        )
        op.create_index(
            "ix_leave_approver_reassignments_leave",
            "leave_approver_reassignments",
            ["leave_request_id", "created_at"],
        )
        op.create_index(
            "ix_leave_approver_reassignments_company",
            "leave_approver_reassignments",
            ["company_id", "created_at"],
        )
        op.create_index(
            "ix_leave_approver_reassignments_applicant",
            "leave_approver_reassignments",
            ["applicant_id"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "leave_approver_reassignments" in tables:
        op.drop_index("ix_leave_approver_reassignments_applicant", table_name="leave_approver_reassignments")
        op.drop_index("ix_leave_approver_reassignments_company", table_name="leave_approver_reassignments")
        op.drop_index("ix_leave_approver_reassignments_leave", table_name="leave_approver_reassignments")
        op.drop_table("leave_approver_reassignments")

    if "leave_review_events" in tables:
        lre_fks = _fks(insp, "leave_review_events")
        if "fk_leave_review_events_assigned_executive_id" in lre_fks:
            op.drop_constraint("fk_leave_review_events_assigned_executive_id", "leave_review_events", type_="foreignkey")
        if "fk_leave_review_events_applicant_id" in lre_fks:
            op.drop_constraint("fk_leave_review_events_applicant_id", "leave_review_events", type_="foreignkey")
        lre_cols = _cols(insp, "leave_review_events")
        for col_name in (
            "new_status",
            "previous_status",
            "reviewer_role",
            "assigned_executive_id",
            "applicant_role",
            "applicant_id",
        ):
            if col_name in lre_cols:
                op.drop_column("leave_review_events", col_name)

    if "leave_requests" in tables:
        lr_idxs = _idxs(insp, "leave_requests")
        if "ix_leave_requests_applicant_role_status" in lr_idxs:
            op.drop_index("ix_leave_requests_applicant_role_status", table_name="leave_requests")
        if "ix_leave_requests_assigned_approver_status" in lr_idxs:
            op.drop_index("ix_leave_requests_assigned_approver_status", table_name="leave_requests")
        lr_fks = _fks(insp, "leave_requests")
        if "fk_leave_requests_assigned_approver_id" in lr_fks:
            op.drop_constraint("fk_leave_requests_assigned_approver_id", "leave_requests", type_="foreignkey")
        lr_cols = _cols(insp, "leave_requests")
        if "assigned_approver_id" in lr_cols:
            op.drop_column("leave_requests", "assigned_approver_id")
        if "applicant_role" in lr_cols:
            op.drop_column("leave_requests", "applicant_role")
