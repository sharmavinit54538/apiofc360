"""Drop 10 exact duplicate ix_* indexes that duplicate uq_* unique constraints.

Revision ID: 20261221160000
Revises: 20261221150000
Create Date: 2026-12-21 16:00:00
"""

from alembic import op

revision = "20261221160000"
down_revision = "20261221150000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS public.ix_employee_invitations_token;")
    op.execute("DROP INDEX IF EXISTS public.ix_user_mfa_user_id;")
    op.execute("DROP INDEX IF EXISTS public.ix_connect_sound_user_id;")
    op.execute("DROP INDEX IF EXISTS public.ix_digital_twin_employee_id;")
    op.execute("DROP INDEX IF EXISTS public.ix_interview_invitations_token;")
    op.execute("DROP INDEX IF EXISTS public.ix_asset_settings_company_id;")
    op.execute("DROP INDEX IF EXISTS public.ix_document_settings_company_id;")
    op.execute("DROP INDEX IF EXISTS public.ix_payslip_documents_verification_token;")
    op.execute("DROP INDEX IF EXISTS public.ix_leave_settings_company_id;")
    op.execute("DROP INDEX IF EXISTS public.ix_employee_settings_company_id;")


def downgrade() -> None:
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_employee_invitations_token "
        "ON public.employee_invitations USING btree (token);"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_user_mfa_user_id "
        "ON public.user_mfa USING btree (user_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_connect_sound_user_id "
        "ON public.connect_user_sound_settings USING btree (user_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_digital_twin_employee_id "
        "ON public.employee_digital_twins USING btree (employee_id);"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_interview_invitations_token "
        "ON public.interview_invitations USING btree (token);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_asset_settings_company_id "
        "ON public.asset_settings USING btree (company_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_document_settings_company_id "
        "ON public.document_settings USING btree (company_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_payslip_documents_verification_token "
        "ON public.payslip_documents USING btree (verification_token);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_leave_settings_company_id "
        "ON public.leave_settings USING btree (company_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_employee_settings_company_id "
        "ON public.employee_settings USING btree (company_id);"
    )
