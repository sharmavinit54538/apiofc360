"""Scope document_templates unique name constraint per company.

Revision ID: 20261210000100
Revises: 20261209150000
Create Date: 2026-12-10 00:01:00.000000

"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "20261210000100"
down_revision = "20261209150000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("uq_document_templates_name", "document_templates", type_="unique")
    op.create_unique_constraint(
        "uq_document_templates_company_name",
        "document_templates",
        ["company_id", "name"],
    )
    op.create_index(
        "uq_document_templates_global_name",
        "document_templates",
        ["name"],
        unique=True,
        postgresql_where=sa.text("company_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_document_templates_global_name", table_name="document_templates")
    op.drop_constraint("uq_document_templates_company_name", "document_templates", type_="unique")
    op.create_unique_constraint("uq_document_templates_name", "document_templates", ["name"])
