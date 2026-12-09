"""remediate_requisitions_jobs_linking

Revision ID: 20261209150000
Revises: 3fb42e931239
Create Date: 2026-12-09 15:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261209150000"
down_revision: Union[str, None] = "3fb42e931239"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Extend job_requisitions with tenant scoping, normalized master-data refs, and workflow tracking
    op.add_column("job_requisitions", sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("job_requisitions", sa.Column("department_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("job_requisitions", sa.Column("designation_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("job_requisitions", sa.Column("office_location_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("job_requisitions", sa.Column("branch_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("job_requisitions", sa.Column("hiring_manager_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("job_requisitions", sa.Column("converted_job_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("job_requisitions", sa.Column("idempotency_key", sa.String(length=120), nullable=True))
    op.add_column("job_requisitions", sa.Column("designation", sa.String(length=100), nullable=True))
    op.add_column("job_requisitions", sa.Column("filled_vacancies", sa.Integer(), server_default=sa.text("0"), nullable=False))
    op.add_column("job_requisitions", sa.Column("planned_quarter", sa.String(length=20), nullable=True))
    op.add_column("job_requisitions", sa.Column("priority", sa.String(length=20), server_default=sa.text("'MEDIUM'"), nullable=False))
    op.add_column("job_requisitions", sa.Column("experience_level", sa.String(length=60), nullable=True))
    op.add_column("job_requisitions", sa.Column("skills", sa.JSON(), nullable=True))
    op.add_column("job_requisitions", sa.Column("hiring_budget", sa.Numeric(precision=14, scale=2), nullable=True))
    op.add_column("job_requisitions", sa.Column("currency", sa.String(length=10), server_default=sa.text("'INR'"), nullable=False))
    op.add_column("job_requisitions", sa.Column("location", sa.String(length=100), nullable=True))
    op.add_column("job_requisitions", sa.Column("work_mode", sa.String(length=30), nullable=True))
    op.add_column("job_requisitions", sa.Column("employment_type", sa.String(length=30), server_default=sa.text("'FULL_TIME'"), nullable=False))
    op.add_column("job_requisitions", sa.Column("justification", sa.Text(), nullable=True))
    op.add_column("job_requisitions", sa.Column("cancelled_by", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("job_requisitions", sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("job_requisitions", sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True))

    op.create_index("ix_job_requisitions_status", "job_requisitions", ["status"], unique=False)
    op.create_index("ix_job_requisitions_company_id", "job_requisitions", ["company_id"], unique=False)
    op.create_index("ix_job_requisitions_company_idempotency", "job_requisitions", ["company_id", "idempotency_key"], unique=True)

    op.create_foreign_key("fk_job_requisitions_company_id", "job_requisitions", "companies", ["company_id"], ["id"], ondelete="CASCADE")
    op.create_foreign_key("fk_job_requisitions_department_id", "job_requisitions", "departments", ["department_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key("fk_job_requisitions_designation_id", "job_requisitions", "designations", ["designation_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key("fk_job_requisitions_office_location_id", "job_requisitions", "office_locations", ["office_location_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key("fk_job_requisitions_branch_id", "job_requisitions", "branches", ["branch_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key("fk_job_requisitions_hiring_manager_id", "job_requisitions", "users", ["hiring_manager_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key("fk_job_requisitions_cancelled_by", "job_requisitions", "users", ["cancelled_by"], ["id"], ondelete="SET NULL")
    op.create_foreign_key("fk_job_requisitions_converted_job_id", "job_requisitions", "jobs", ["converted_job_id"], ["id"], ondelete="SET NULL")

    # 2. Create job_requisition_approval_history table
    op.create_table(
        "job_requisition_approval_history",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("requisition_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("action", sa.String(length=30), nullable=False),
        sa.Column("actor_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("actor_role", sa.String(length=50), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("previous_status", sa.String(length=20), nullable=True),
        sa.Column("new_status", sa.String(length=20), nullable=False),
        sa.Column("metadata", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["requisition_id"], ["job_requisitions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_job_req_hist_requisition_id", "job_requisition_approval_history", ["requisition_id"], unique=False)

    # 3. Extend jobs with requisition linkage and normalized master-data refs
    op.add_column("jobs", sa.Column("requisition_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("jobs", sa.Column("department_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("jobs", sa.Column("designation_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("jobs", sa.Column("office_location_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("jobs", sa.Column("branch_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("jobs", sa.Column("hiring_manager_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("jobs", sa.Column("idempotency_key", sa.String(length=120), nullable=True))

    op.create_index("ix_jobs_requisition_id", "jobs", ["requisition_id"], unique=False)
    op.create_index("ix_jobs_company_idempotency", "jobs", ["company_id", "idempotency_key"], unique=True)

    op.create_foreign_key("fk_jobs_requisition_id", "jobs", "job_requisitions", ["requisition_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key("fk_jobs_department_id", "jobs", "departments", ["department_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key("fk_jobs_designation_id", "jobs", "designations", ["designation_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key("fk_jobs_office_location_id", "jobs", "office_locations", ["office_location_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key("fk_jobs_branch_id", "jobs", "branches", ["branch_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key("fk_jobs_hiring_manager_id", "jobs", "users", ["hiring_manager_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    for fk in (
        "fk_jobs_hiring_manager_id",
        "fk_jobs_branch_id",
        "fk_jobs_office_location_id",
        "fk_jobs_designation_id",
        "fk_jobs_department_id",
        "fk_jobs_requisition_id",
    ):
        op.drop_constraint(fk, "jobs", type_="foreignkey")
    op.drop_index("ix_jobs_company_idempotency", table_name="jobs")
    op.drop_index("ix_jobs_requisition_id", table_name="jobs")
    for col in (
        "idempotency_key",
        "hiring_manager_id",
        "branch_id",
        "office_location_id",
        "designation_id",
        "department_id",
        "requisition_id",
    ):
        op.drop_column("jobs", col)

    op.drop_index("ix_job_req_hist_requisition_id", table_name="job_requisition_approval_history")
    op.drop_table("job_requisition_approval_history")

    for fk in (
        "fk_job_requisitions_converted_job_id",
        "fk_job_requisitions_cancelled_by",
        "fk_job_requisitions_hiring_manager_id",
        "fk_job_requisitions_branch_id",
        "fk_job_requisitions_office_location_id",
        "fk_job_requisitions_designation_id",
        "fk_job_requisitions_department_id",
        "fk_job_requisitions_company_id",
    ):
        op.drop_constraint(fk, "job_requisitions", type_="foreignkey")
    op.drop_index("ix_job_requisitions_company_idempotency", table_name="job_requisitions")
    op.drop_index("ix_job_requisitions_company_id", table_name="job_requisitions")
    op.drop_index("ix_job_requisitions_status", table_name="job_requisitions")
    for col in (
        "cancelled_at",
        "approved_at",
        "cancelled_by",
        "justification",
        "employment_type",
        "work_mode",
        "location",
        "currency",
        "hiring_budget",
        "skills",
        "experience_level",
        "priority",
        "planned_quarter",
        "filled_vacancies",
        "designation",
        "idempotency_key",
        "converted_job_id",
        "hiring_manager_id",
        "branch_id",
        "office_location_id",
        "designation_id",
        "department_id",
        "company_id",
    ):
        op.drop_column("job_requisitions", col)
