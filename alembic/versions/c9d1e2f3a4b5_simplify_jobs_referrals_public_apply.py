"""Add universal job details, employee referral config/links, and public application fields.

Revision ID: c9d1e2f3a4b5
Revises: c9d0e1f2a3b4
Create Date: 2026-12-04 07:35:00.000000
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

_ALEMBIC_DIR = str(Path(__file__).resolve().parents[1])
if _ALEMBIC_DIR not in sys.path:
    sys.path.insert(0, _ALEMBIC_DIR)

from helpers import (  # noqa: E402
    safe_add_column,
    safe_create_foreign_key,
    safe_create_index,
    safe_create_table,
    safe_drop_column,
    safe_drop_constraint,
    safe_drop_index,
    safe_drop_table,
    table_exists,
)

revision: str = "c9d1e2f3a4b5"
down_revision: Union[str, None] = "c9d0e1f2a3b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()

    # 1. Jobs: universal categories, work mode, currency, salary visibility, referral config, public form config
    safe_add_column("jobs", sa.Column("category", sa.String(length=100), nullable=True))
    safe_add_column(
        "jobs",
        sa.Column("work_mode", sa.String(length=30), nullable=False, server_default=sa.text("'On-site'")),
    )
    safe_add_column(
        "jobs",
        sa.Column("currency", sa.String(length=10), nullable=False, server_default=sa.text("'INR'")),
    )
    safe_add_column("jobs", sa.Column("experience_level", sa.String(length=60), nullable=True))
    safe_add_column(
        "jobs",
        sa.Column("salary_visible", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    safe_add_column(
        "jobs",
        sa.Column("referral_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    safe_add_column("jobs", sa.Column("referral_bonus_amount", sa.Numeric(14, 2), nullable=True))
    safe_add_column("jobs", sa.Column("referral_deadline", sa.Date(), nullable=True))
    safe_add_column("jobs", sa.Column("referral_eligibility", sa.Text(), nullable=True))
    safe_add_column("jobs", sa.Column("referral_instructions", sa.Text(), nullable=True))
    safe_add_column("jobs", sa.Column("application_form_config", sa.JSON(), nullable=True))

    # 2. Employee referral links table (opaque referral codes per employee & job)
    safe_create_table(
        "employee_referral_links",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("referral_code", sa.String(length=64), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("employee_id", "job_id", name="uq_employee_referral_link_emp_job"),
        ],
    )
    safe_create_foreign_key(
        "fk_employee_referral_links_company_id",
        "employee_referral_links",
        "companies",
        ["company_id"],
        ["id"],
        ondelete="CASCADE",
    )
    safe_create_foreign_key(
        "fk_employee_referral_links_employee_id",
        "employee_referral_links",
        "employees",
        ["employee_id"],
        ["id"],
        ondelete="CASCADE",
    )
    safe_create_foreign_key(
        "fk_employee_referral_links_job_id",
        "employee_referral_links",
        "jobs",
        ["job_id"],
        ["id"],
        ondelete="CASCADE",
    )
    safe_create_index(
        "ix_employee_referral_links_code",
        "employee_referral_links",
        ["referral_code"],
        unique=True,
    )
    safe_create_index(
        "ix_employee_referral_links_company_id",
        "employee_referral_links",
        ["company_id"],
    )

    # 3. Candidate referrals: tenant scope, application link, candidate snapshot, eligibility
    safe_add_column("candidate_referrals", sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("candidate_referrals", sa.Column("application_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("candidate_referrals", sa.Column("referral_code", sa.String(length=64), nullable=True))
    safe_add_column("candidate_referrals", sa.Column("candidate_name", sa.String(length=200), nullable=True))
    safe_add_column("candidate_referrals", sa.Column("candidate_email", sa.String(length=255), nullable=True))
    safe_add_column("candidate_referrals", sa.Column("candidate_phone", sa.String(length=30), nullable=True))
    safe_add_column("candidate_referrals", sa.Column("notes", sa.Text(), nullable=True))
    safe_add_column(
        "candidate_referrals",
        sa.Column("bonus_eligible", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    safe_create_foreign_key(
        "fk_candidate_referrals_company_id",
        "candidate_referrals",
        "companies",
        ["company_id"],
        ["id"],
        ondelete="CASCADE",
    )
    safe_create_foreign_key(
        "fk_candidate_referrals_application_id",
        "candidate_referrals",
        "applications",
        ["application_id"],
        ["id"],
        ondelete="SET NULL",
    )
    safe_create_index("ix_candidate_referrals_company_id", "candidate_referrals", ["company_id"])
    safe_create_index("ix_candidate_referrals_job_emp", "candidate_referrals", ["job_id", "employee_id"])
    safe_create_index("ix_candidate_referrals_referral_code", "candidate_referrals", ["referral_code"])

    # 4. Applications: relax country/state/city for universal simplified location + add referral attribution
    if table_exists("applications", bind=bind):
        for col_name in ("country", "state", "city"):
            op.alter_column("applications", col_name, existing_type=sa.String(length=100), nullable=True)

    safe_add_column("applications", sa.Column("current_location", sa.String(length=200), nullable=True))
    safe_add_column("applications", sa.Column("skills", sa.JSON(), nullable=True))
    safe_add_column("applications", sa.Column("referral_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("applications", sa.Column("referral_code", sa.String(length=64), nullable=True))
    safe_add_column("applications", sa.Column("referred_by_employee_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column(
        "applications",
        sa.Column("source", sa.String(length=50), nullable=True, server_default=sa.text("'CAREER_SITE'")),
    )
    safe_create_foreign_key(
        "fk_applications_referral_id",
        "applications",
        "candidate_referrals",
        ["referral_id"],
        ["id"],
        ondelete="SET NULL",
    )
    safe_create_foreign_key(
        "fk_applications_referred_by_employee_id",
        "applications",
        "employees",
        ["referred_by_employee_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    safe_drop_constraint("fk_applications_referred_by_employee_id", "applications", "foreignkey")
    safe_drop_constraint("fk_applications_referral_id", "applications", "foreignkey")
    for col in ("source", "referred_by_employee_id", "referral_code", "referral_id", "skills", "current_location"):
        safe_drop_column("applications", col)

    safe_drop_index("ix_candidate_referrals_referral_code", table_name="candidate_referrals")
    safe_drop_index("ix_candidate_referrals_job_emp", table_name="candidate_referrals")
    safe_drop_index("ix_candidate_referrals_company_id", table_name="candidate_referrals")
    safe_drop_constraint("fk_candidate_referrals_application_id", "candidate_referrals", "foreignkey")
    safe_drop_constraint("fk_candidate_referrals_company_id", "candidate_referrals", "foreignkey")
    for col in (
        "bonus_eligible",
        "notes",
        "candidate_phone",
        "candidate_email",
        "candidate_name",
        "referral_code",
        "application_id",
        "company_id",
    ):
        safe_drop_column("candidate_referrals", col)

    safe_drop_index("ix_employee_referral_links_company_id", table_name="employee_referral_links")
    safe_drop_index("ix_employee_referral_links_code", table_name="employee_referral_links")
    safe_drop_table("employee_referral_links")

    for col in (
        "application_form_config",
        "referral_instructions",
        "referral_eligibility",
        "referral_deadline",
        "referral_bonus_amount",
        "referral_enabled",
        "salary_visible",
        "experience_level",
        "currency",
        "work_mode",
        "category",
    ):
        safe_drop_column("jobs", col)
