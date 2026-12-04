"""Link exit FnF projections to authoritative payroll settlements.

Revision ID: 20261204140000
Revises: 20261204130000
Create Date: 2026-12-04 14:00:00.000000

The exit-side row is a compatibility projection only. Payroll V2 owns the
settlement calculation, approval, and payment record. Existing duplicate V2
settlements are reported and block this migration; the migration never chooses
or deletes a financial record.
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "20261204140000"
down_revision: Union[str, None] = "20261204130000"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("fnf_settlements") or not inspector.has_table("full_and_final_settlements"):
        raise RuntimeError("FnF tables are missing; refusing to create partial settlement linkage.")

    legacy_columns = {column["name"] for column in inspector.get_columns("fnf_settlements")}
    if "payroll_settlement_id" not in legacy_columns:
        op.add_column(
            "fnf_settlements",
            sa.Column("payroll_settlement_id", sa.Uuid(), nullable=True),
        )
    legacy_fks = {fk.get("name") for fk in inspector.get_foreign_keys("fnf_settlements")}
    if "fk_fnf_settlements_payroll_settlement" not in legacy_fks:
        op.create_foreign_key(
            "fk_fnf_settlements_payroll_settlement",
            "fnf_settlements",
            "full_and_final_settlements",
            ["payroll_settlement_id"],
            ["id"],
            ondelete="SET NULL",
        )

    legacy_indexes = {idx["name"] for idx in inspector.get_indexes("fnf_settlements")}
    if "uq_fnf_settlements_payroll_settlement_id" not in legacy_indexes:
        op.create_index(
            "uq_fnf_settlements_payroll_settlement_id",
            "fnf_settlements",
            ["payroll_settlement_id"],
            unique=True,
            postgresql_where=sa.text("payroll_settlement_id IS NOT NULL"),
        )

    duplicates = bind.execute(sa.text(
        "SELECT exit_id, count(*) AS n FROM full_and_final_settlements "
        "WHERE exit_id IS NOT NULL GROUP BY exit_id HAVING count(*) > 1 LIMIT 10"
    )).mappings().all()
    if duplicates:
        examples = ", ".join(f"{row['exit_id']} ({row['n']} rows)" for row in duplicates)
        raise RuntimeError(
            "Multiple Payroll V2 settlements reference the same exit; authorized "
            f"reconciliation is required before adding uniqueness: {examples}"
        )

    payroll_indexes = {idx["name"] for idx in inspector.get_indexes("full_and_final_settlements")}
    if "uq_full_and_final_settlements_exit_id" not in payroll_indexes:
        op.create_index(
            "uq_full_and_final_settlements_exit_id",
            "full_and_final_settlements",
            ["exit_id"],
            unique=True,
            postgresql_where=sa.text("exit_id IS NOT NULL"),
        )


def downgrade() -> None:
    op.drop_index("uq_full_and_final_settlements_exit_id", table_name="full_and_final_settlements")
    op.drop_index("uq_fnf_settlements_payroll_settlement_id", table_name="fnf_settlements")
    op.drop_constraint("fk_fnf_settlements_payroll_settlement", "fnf_settlements", type_="foreignkey")
    op.drop_column("fnf_settlements", "payroll_settlement_id")
