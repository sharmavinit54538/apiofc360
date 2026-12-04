"""Merge the leave attachment and payroll/security remediation branches.

Revision ID: 20261204130000
Revises: 20261204100001, 20261204120000
Create Date: 2026-12-04 13:00:00.000000

This is a graph-only merge. Both parent revisions remain part of the upgrade
path; no schema operation or data rewrite is performed here.
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "20261204130000"
down_revision: Union[str, tuple[str, str], None] = (
    "20261204100001",
    "20261204120000",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    # A merge revision has no schema changes to reverse.
    pass
