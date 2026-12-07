"""Extend the registry for exit-only whole sources; no historical backfill."""
import os
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
revision = "20261206110000"
down_revision = "20261206100000"
branch_labels = None
depends_on = None

def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        raise RuntimeError("PostgreSQL required")
    op.drop_constraint(op.f("ck_payroll_financial_sources_pfs_type"), "payroll_financial_sources", type_="check")
    op.create_check_constraint(op.f("ck_payroll_financial_sources_pfs_type"), "payroll_financial_sources", "source_type IN ('ARREAR','VARIABLE_INPUT','LEAVE_ENCASHMENT','LOAN_RECOVERY','BONUS_AWARD','REIMBURSEMENT_CLAIM')")
    op.add_column("leave_balances", sa.Column("encashed_days", sa.Numeric(8, 2), nullable=False, server_default=sa.text("0")))
    op.create_check_constraint(op.f("ck_leave_balances_encashed_days_nonnegative"), "leave_balances", "encashed_days >= 0")
    op.add_column("advance_loan_installments", sa.Column("fnf_settlement_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(op.f("fk_advance_loan_installments_fnf_settlement_id_full_and_final_settlements"), "advance_loan_installments", "full_and_final_settlements", ["fnf_settlement_id"], ["id"], ondelete="RESTRICT")

def downgrade():
    raise RuntimeError("Financial history cannot be dropped automatically; use an audited compensating migration.")
