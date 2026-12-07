"""Add Phase 1 statutory columns and PF Form 11 / IW / Higher Pension profile tables.

Revision ID: 20261207100001
Revises: 20261207100000
Create Date: 2026-12-07 10:00:01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261207100001"
down_revision = "20261207100000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("branches", sa.Column("city", sa.String(length=100), nullable=True))
    op.add_column("branches", sa.Column("municipality_code", sa.String(length=60), nullable=True))
    op.add_column("branches", sa.Column("establishment_type", sa.String(length=40), nullable=True))
    op.add_column("branches", sa.Column("establishment_employee_count", sa.Integer(), nullable=True))
    op.add_column("branches", sa.Column("sub_territory", sa.String(length=20), nullable=True))

    op.add_column("employees", sa.Column("municipality_code", sa.String(length=60), nullable=True))
    op.add_column("employees", sa.Column("employee_lwf_category", sa.String(length=30), nullable=True))
    op.add_column(
        "employees",
        sa.Column("is_apprentice", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "employees",
        sa.Column("is_part_time", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "employees",
        sa.Column("is_armed_forces_exempt", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "employees",
        sa.Column("residency_status", sa.String(length=20), nullable=False, server_default=sa.text("'RESIDENT'")),
    )
    op.add_column(
        "employees",
        sa.Column("previous_employer_pt_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
    )

    op.create_table(
        "employee_form11_declarations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("employee_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("declaration_date", sa.Date(), nullable=False),
        sa.Column("previous_epf_member", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("previous_eps_member", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("previous_uan", sa.String(length=20), nullable=True),
        sa.Column("previous_exit_date", sa.Date(), nullable=True),
        sa.Column("scheme_certificate_no", sa.String(length=64), nullable=True),
        sa.Column("ppo_number", sa.String(length=64), nullable=True),
        sa.Column("joining_date", sa.Date(), nullable=True),
        sa.Column("joining_wages_paise", sa.BigInteger(), nullable=True),
        sa.Column("is_first_time_employment", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("excluded_employee_status", sa.String(length=40), nullable=False, server_default=sa.text("'NONE'")),
        sa.Column("is_international_worker", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("country_of_origin", sa.String(length=60), nullable=True),
        sa.Column("evidence_ref", sa.String(length=120), nullable=True),
        sa.Column("verification_status", sa.String(length=30), nullable=False, server_default=sa.text("'PENDING'")),
        sa.Column("verified_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("remarks", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("company_id", "employee_id", name="uq_form11_company_employee"),
    )
    op.create_index("ix_form11_emp_status", "employee_form11_declarations", ["employee_id", "verification_status"])

    op.create_table(
        "employee_international_worker_profiles",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("employee_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("nationality", sa.String(length=60), nullable=False),
        sa.Column("passport_country", sa.String(length=60), nullable=False),
        sa.Column("passport_expiry_date", sa.Date(), nullable=True),
        sa.Column("ssa_country_code", sa.String(length=10), nullable=True),
        sa.Column("has_certificate_of_coverage", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("coc_number", sa.String(length=80), nullable=True),
        sa.Column("coc_issuing_country", sa.String(length=60), nullable=True),
        sa.Column("coc_valid_from", sa.Date(), nullable=True),
        sa.Column("coc_valid_to", sa.Date(), nullable=True),
        sa.Column("exemption_scope", sa.String(length=40), nullable=False, server_default=sa.text("'NONE'")),
        sa.Column("legal_review_status", sa.String(length=40), nullable=False, server_default=sa.text("'PENDING_REVIEW'")),
        sa.Column("reviewed_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("legal_notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("company_id", "employee_id", name="uq_iw_profile_company_employee"),
    )
    op.create_index("ix_iw_profile_emp_coc", "employee_international_worker_profiles", ["employee_id", "coc_valid_to"])

    op.create_table(
        "pf_higher_wage_authorizations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("employee_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("authorization_type", sa.String(length=30), nullable=False),
        sa.Column("employee_consent_ref", sa.String(length=120), nullable=True),
        sa.Column("employee_consented_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("employer_auth_ref", sa.String(length=120), nullable=True),
        sa.Column("employer_authorized_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("employer_authorized_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("epfo_joint_option_ref", sa.String(length=120), nullable=True),
        sa.Column("epfo_approval_status", sa.String(length=30), nullable=False, server_default=sa.text("'DRAFT'")),
        sa.Column("epfo_approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("is_pre_2014_continuous_member", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("additional_eps_1_16_pct_applicable", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "company_id", "employee_id", "authorization_type", "effective_from",
            name="uq_pf_higher_wage_auth_emp_type_eff",
        ),
    )
    op.create_index("ix_pf_higher_wage_auth_emp_status", "pf_higher_wage_authorizations", ["employee_id", "epfo_approval_status"])


def downgrade() -> None:
    op.drop_index("ix_pf_higher_wage_auth_emp_status", table_name="pf_higher_wage_authorizations")
    op.drop_table("pf_higher_wage_authorizations")
    op.drop_index("ix_iw_profile_emp_coc", table_name="employee_international_worker_profiles")
    op.drop_table("employee_international_worker_profiles")
    op.drop_index("ix_form11_emp_status", table_name="employee_form11_declarations")
    op.drop_table("employee_form11_declarations")

    for col in (
        "previous_employer_pt_paise",
        "residency_status",
        "is_armed_forces_exempt",
        "is_part_time",
        "is_apprentice",
        "employee_lwf_category",
        "municipality_code",
    ):
        op.drop_column("employees", col)

    for col in (
        "sub_territory",
        "establishment_employee_count",
        "establishment_type",
        "municipality_code",
        "city",
    ):
        op.drop_column("branches", col)
