"""Change employee_id unique constraint from global to composite (company_id, employee_id).

Revision ID: f1e2d3c4b5a6
Revises: e1a4b9c3d201
Create Date: 2026-11-30 00:00:00.000000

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
    safe_create_index,
    safe_drop_index,
)


revision: str = "f1e2d3c4b5a6"
down_revision: Union[str, None] = "e1a4b9c3d201"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Drop the old global unique index on employee_id
    safe_drop_index("ix_employees_employee_id", table_name="employees")
    
    # Create composite unique index on (company_id, employee_id)
    safe_create_index(
        "ix_employees_company_employee_id",
        "employees",
        ["company_id", "employee_id"],
        unique=True,
    )
    
    # Create non-unique index on employee_id for lookups
    safe_create_index(
        "ix_employees_employee_id",
        "employees",
        ["employee_id"],
        unique=False,
    )


def downgrade() -> None:
    # Drop the composite unique index
    safe_drop_index("ix_employees_company_employee_id", table_name="employees")
    
    # Drop the non-unique index on employee_id
    safe_drop_index("ix_employees_employee_id", table_name="employees")
    
    # Recreate the global unique index on employee_id
    safe_create_index(
        "ix_employees_employee_id",
        "employees",
        ["employee_id"],
        unique=True,
    )