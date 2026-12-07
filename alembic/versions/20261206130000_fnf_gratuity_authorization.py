"""Persist independently attested gratuity entitlement decisions (review rollout)."""
import os
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '20261206130000'
down_revision = '20261206120000'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if (bind.dialect.name != 'postgresql' or os.getenv('PAYROLL_TEST_DISPOSABLE') != '1'
            or bind.scalar(sa.text('SELECT current_database()')) != 'payroll_verify_f0d28ca51a70'):
        raise RuntimeError('Review migration restricted to named disposable PostgreSQL database')
    def fk(name, target):
        return sa.Column(name, postgresql.UUID(as_uuid=True), sa.ForeignKey(target, ondelete='RESTRICT'), nullable=False)
    op.create_table('fnf_gratuity_authorizations',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        fk('company_id', 'companies.id'), fk('employee_id', 'employees.id'),
        fk('settlement_id', 'full_and_final_settlements.id'), fk('actor_id', 'users.id'),
        sa.Column('actor_role', sa.String(50), nullable=False),
        sa.Column('reviewed_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('snapshot_hash', sa.String(64), nullable=False),
        sa.Column('wage_paise', sa.BigInteger, nullable=False),
        sa.Column('amount_paise', sa.BigInteger, nullable=False),
        sa.Column('uncapped_amount_paise', sa.BigInteger, nullable=False),
        sa.Column('statutory_cap_paise', sa.BigInteger, nullable=False),
        sa.Column('evidence', sa.JSON, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('company_id', 'settlement_id', 'reviewed_at', name='uq_fnf_gratuity_review'),
        sa.CheckConstraint('amount_paise > 0 AND uncapped_amount_paise >= amount_paise AND statutory_cap_paise >= amount_paise AND wage_paise > 0', name='ck_fnf_gratuity_amounts'))


def downgrade():
    raise RuntimeError('Do not remove financial authorization history automatically')
