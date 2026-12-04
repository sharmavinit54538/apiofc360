"""Add explicit announcement audience targets."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "b7c8d9e0f1a2"
down_revision = "a8f1c2d3e4b5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("announcements", sa.Column("publish_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("announcements", sa.Column("target_role", sa.String(50), nullable=True))
    op.add_column("announcements", sa.Column("target_designation", sa.String(100), nullable=True))
    op.add_column("announcements", sa.Column("target_employee_ids", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("announcements", "target_employee_ids")
    op.drop_column("announcements", "target_designation")
    op.drop_column("announcements", "target_role")
    op.drop_column("announcements", "publish_at")
