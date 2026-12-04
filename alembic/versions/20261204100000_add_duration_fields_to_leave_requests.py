"""Add duration_type and half_day_dates to leave_requests."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261204100000"
down_revision = "f4799539de17"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Add duration_type column
    op.add_column(
        "leave_requests",
        sa.Column(
            "duration_type",
            sa.String(20),
            nullable=False,
            server_default="FULL_DAY",
        ),
    )
    # Add half_day_dates column
    op.add_column(
        "leave_requests",
        sa.Column(
            "half_day_dates",
            sa.JSON(),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("leave_requests", "half_day_dates")
    op.drop_column("leave_requests", "duration_type")
