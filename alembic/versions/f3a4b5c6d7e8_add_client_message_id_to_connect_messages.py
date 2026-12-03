"""Add client_message_id and scoped partial unique indexes to connect_messages.

Revision ID: f3a4b5c6d7e8
Revises: f2a3b4c5d6e7
Create Date: 2026-12-03 11:20:00.000000
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa

_ALEMBIC_DIR = str(Path(__file__).resolve().parents[1])
if _ALEMBIC_DIR not in sys.path:
    sys.path.insert(0, _ALEMBIC_DIR)

from helpers import (  # noqa: E402
    safe_add_column,
    safe_create_index,
    safe_drop_column,
    safe_drop_index,
)

revision: str = "f3a4b5c6d7e8"
down_revision: Union[str, None] = "f2a3b4c5d6e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    safe_add_column(
        "connect_messages",
        sa.Column("client_message_id", sa.String(length=64), nullable=True),
    )
    safe_create_index(
        "ix_connect_messages_conv_client_msg_id",
        "connect_messages",
        ["company_id", "sender_id", "conversation_id", "client_message_id"],
        unique=True,
        postgresql_where="client_message_id IS NOT NULL AND conversation_id IS NOT NULL AND parent_message_id IS NULL",
    )
    safe_create_index(
        "ix_connect_messages_chan_client_msg_id",
        "connect_messages",
        ["company_id", "sender_id", "channel_id", "client_message_id"],
        unique=True,
        postgresql_where="client_message_id IS NOT NULL AND channel_id IS NOT NULL AND parent_message_id IS NULL",
    )
    safe_create_index(
        "ix_connect_messages_thread_client_msg_id",
        "connect_messages",
        ["company_id", "sender_id", "parent_message_id", "client_message_id"],
        unique=True,
        postgresql_where="client_message_id IS NOT NULL AND parent_message_id IS NOT NULL",
    )


def downgrade() -> None:
    safe_drop_index("ix_connect_messages_thread_client_msg_id", table_name="connect_messages")
    safe_drop_index("ix_connect_messages_chan_client_msg_id", table_name="connect_messages")
    safe_drop_index("ix_connect_messages_conv_client_msg_id", table_name="connect_messages")
    safe_drop_column("connect_messages", "client_message_id")
