"""Replace uq_payroll_run_company_period constraint with partial unique index excluding CANCELLED/VOID/REJECTED.

Revision ID: 20261224160000
Revises: 20261224130000
Create Date: 2026-12-24 16:00:00
"""

from alembic import op

revision = "20261224160000"
down_revision = "20261224130000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS uq_payroll_run_company_period;")
    op.execute("DROP INDEX IF EXISTS uq_payroll_run_company_period;")
    op.execute(
        """
        CREATE UNIQUE INDEX uq_payroll_run_company_period
        ON payroll_runs (company_id, legal_entity_id, period_month, period_year)
        NULLS NOT DISTINCT
        WHERE status NOT IN ('CANCELLED', 'VOID', 'REJECTED');
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_payroll_run_company_period;")
    op.execute(
        """
        ALTER TABLE payroll_runs
        ADD CONSTRAINT uq_payroll_run_company_period
        UNIQUE NULLS NOT DISTINCT (company_id, legal_entity_id, period_month, period_year);
        """
    )
