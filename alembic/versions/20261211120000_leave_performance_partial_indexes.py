"""Add partial indexes for Leave API pending/balance queries and active employee filtering.

Revision ID: 20261211120000
Revises: 20261210143000
Create Date: 2026-12-11 12:00:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261211120000"
down_revision: Union[str, None] = "20261210143000"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _existing_indexes(bind, table_name: str) -> set[str]:
    return {idx["name"] for idx in sa.inspect(bind).get_indexes(table_name, schema="public")}


def upgrade() -> None:
    bind = op.get_bind()

    lr_indexes = _existing_indexes(bind, "leave_requests")
    if "ix_leave_requests_pending_emp_sort" not in lr_indexes:
        op.create_index(
            "ix_leave_requests_pending_emp_sort",
            "leave_requests",
            ["employee_id", "start_date", "created_at"],
            postgresql_where=sa.text("status = 'PENDING'"),
        )
    if "ix_leave_requests_pending_emp_type" not in lr_indexes:
        op.create_index(
            "ix_leave_requests_pending_emp_type",
            "leave_requests",
            ["employee_id", "leave_type"],
            postgresql_where=sa.text("status = 'PENDING'"),
        )

    emp_indexes = _existing_indexes(bind, "employees")
    if "ix_employees_company_active_mgr" not in emp_indexes:
        op.create_index(
            "ix_employees_company_active_mgr",
            "employees",
            ["company_id", "reporting_manager_id", "manager_id"],
            postgresql_where=sa.text("is_deleted = false"),
        )


def downgrade() -> None:
    bind = op.get_bind()

    emp_indexes = _existing_indexes(bind, "employees")
    if "ix_employees_company_active_mgr" in emp_indexes:
        op.drop_index("ix_employees_company_active_mgr", table_name="employees")

    lr_indexes = _existing_indexes(bind, "leave_requests")
    if "ix_leave_requests_pending_emp_type" in lr_indexes:
        op.drop_index("ix_leave_requests_pending_emp_type", table_name="leave_requests")
    if "ix_leave_requests_pending_emp_sort" in lr_indexes:
        op.drop_index("ix_leave_requests_pending_emp_sort", table_name="leave_requests")
