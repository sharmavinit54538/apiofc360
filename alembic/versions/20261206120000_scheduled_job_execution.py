"""Durable scheduled job claims. Review-only migration; no historical backfill."""
import os
from alembic import op
import sqlalchemy as sa
revision = '20261206120000'
down_revision = '20261206110000'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if (bind.dialect.name != 'postgresql' or os.getenv('PAYROLL_TEST_DISPOSABLE') != '1'
            or bind.scalar(sa.text('SELECT current_database()')) != 'payroll_verify_f0d28ca51a70'):
        raise RuntimeError('Review migration restricted to named disposable PostgreSQL database')
    op.create_table('scheduled_job_executions',
        sa.Column('job_name', sa.String(80), nullable=False),
        sa.Column('scope_key', sa.String(100), nullable=False),
        sa.Column('run_window', sa.String(32), nullable=False),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint('job_name', 'scope_key', 'run_window', name='pk_scheduled_job_executions'))


def downgrade():
    raise RuntimeError('Do not remove durable financial job history automatically')
