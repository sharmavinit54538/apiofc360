"""Add verified_at, resend_count, last_sent_at columns and lookup index to otps table.

Revision ID: e1a4b9c3d201
Revises: d9f3c7a82e14
Create Date: 2026-11-29 20:15:00.000000

"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# Ensure alembic directory is importable for idempotent migration helpers
_ALEMBIC_DIR = str(Path(__file__).resolve().parents[1])
if _ALEMBIC_DIR not in sys.path:
    sys.path.insert(0, _ALEMBIC_DIR)

from helpers import (  # noqa: E402
    safe_add_column,
    safe_create_index,
    safe_drop_column,
    safe_drop_index,
)


revision: str = "e1a4b9c3d201"
down_revision: Union[str, None] = "d9f3c7a82e14"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    safe_add_column(
        "otps",
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    safe_add_column(
        "otps",
        sa.Column(
            "resend_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    safe_add_column(
        "otps",
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    safe_create_index(
        "ix_otps_user_purpose_created",
        "otps",
        ["user_id", "purpose", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    safe_drop_index("ix_otps_user_purpose_created", table_name="otps")
    safe_drop_column("otps", "last_sent_at")
    safe_drop_column("otps", "resend_count")
    safe_drop_column("otps", "verified_at")
