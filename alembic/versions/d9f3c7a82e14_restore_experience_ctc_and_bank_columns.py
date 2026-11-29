"""Restore experience compensation/metadata and bank account branch/UPI/proof columns on ORM-synced schemas.

Revision ID: d9f3c7a82e14
Revises: c8d2a9e41f07
Create Date: 2026-11-29 18:36:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d9f3c7a82e14"
down_revision: Union[str, None] = "c8d2a9e41f07"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_EXPERIENCE_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("ctc", sa.Numeric(precision=14, scale=2)),
    ("manager_name", sa.String(length=150)),
    ("reason_for_leaving", sa.Text()),
    ("experience_certificate_url", sa.String(length=500)),
    ("relieving_letter_url", sa.String(length=500)),
    ("salary_slip_url", sa.String(length=500)),
)

_BANK_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("branch", sa.String(length=100)),
    ("upi_id", sa.String(length=50)),
    ("cancelled_cheque_url", sa.String(length=500)),
    ("passbook_url", sa.String(length=500)),
)


def _add_missing_columns(table_name: str, columns: tuple[tuple[str, sa.types.TypeEngine], ...]) -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table(table_name):
        return
    existing = {col["name"] for col in insp.get_columns(table_name)}
    for col_name, col_type in columns:
        if col_name not in existing:
            op.add_column(table_name, sa.Column(col_name, col_type, nullable=True))


def _drop_existing_columns(table_name: str, columns: tuple[tuple[str, sa.types.TypeEngine], ...]) -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table(table_name):
        return
    existing = {col["name"] for col in insp.get_columns(table_name)}
    for col_name, _ in reversed(columns):
        if col_name in existing:
            op.drop_column(table_name, col_name)


def upgrade() -> None:
    _add_missing_columns("employee_experience", _EXPERIENCE_COLUMNS)
    _add_missing_columns("employee_bank_accounts", _BANK_COLUMNS)


def downgrade() -> None:
    _drop_existing_columns("employee_bank_accounts", _BANK_COLUMNS)
    _drop_existing_columns("employee_experience", _EXPERIENCE_COLUMNS)
