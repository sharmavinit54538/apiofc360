"""Make salary_structures.employee_id nullable for reusable company-wide templates.

Revision ID: 20261224130000
Revises: 20261221160000
Create Date: 2026-12-24 13:00:00
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261224130000"
down_revision = "20261221160000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "salary_structures",
        "employee_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )


def downgrade() -> None:
    op.execute("DELETE FROM salary_structures WHERE employee_id IS NULL")
    op.alter_column(
        "salary_structures",
        "employee_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )
