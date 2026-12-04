"""Prevent duplicate weekly timesheets without altering existing rows.

Revision ID: c9d0e1f2a3b4
Revises: b7c8d9e0f1a2
"""

from alembic import op
from sqlalchemy import text

revision = "c9d0e1f2a3b4"
down_revision = "b7c8d9e0f1a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    duplicates = bind.execute(text("""
        SELECT employee_id, week_start_date
        FROM timesheets
        GROUP BY employee_id, week_start_date
        HAVING count(*) > 1
        LIMIT 1
    """)).first()
    if duplicates:
        raise RuntimeError(
            "Existing duplicate weekly timesheets require a reviewed data resolution "
            "before applying the uniqueness migration. No records were changed."
        )
    op.create_index("uq_timesheets_employee_week", "timesheets",
                    ["employee_id", "week_start_date"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_timesheets_employee_week", table_name="timesheets")
