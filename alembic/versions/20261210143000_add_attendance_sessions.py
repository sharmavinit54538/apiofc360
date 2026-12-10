"""Add attendance_sessions table and backfill existing attendance rows.

Revision ID: 20261210143000
Revises: 20261210000200
Create Date: 2026-12-10 14:30:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261210143000"
down_revision: Union[str, None] = "20261210000200"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "attendance_sessions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("attendance_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "check_in_time",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("check_out_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_minutes", sa.Float(), nullable=True),
        sa.Column("check_in_latitude", sa.Float(), nullable=True),
        sa.Column("check_in_longitude", sa.Float(), nullable=True),
        sa.Column("check_in_location_accuracy", sa.Float(), nullable=True),
        sa.Column("check_in_device_info", sa.String(length=255), nullable=True),
        sa.Column("check_in_ip_address", sa.String(length=45), nullable=True),
        sa.Column("check_in_image_url", sa.String(length=500), nullable=True),
        sa.Column("check_in_face_distance", sa.Float(), nullable=True),
        sa.Column("check_in_liveness_score", sa.Float(), nullable=True),
        sa.Column("check_out_latitude", sa.Float(), nullable=True),
        sa.Column("check_out_longitude", sa.Float(), nullable=True),
        sa.Column("check_out_location_accuracy", sa.Float(), nullable=True),
        sa.Column("check_out_device_info", sa.String(length=255), nullable=True),
        sa.Column("check_out_ip_address", sa.String(length=45), nullable=True),
        sa.Column("check_out_image_url", sa.String(length=500), nullable=True),
        sa.Column("check_out_face_distance", sa.Float(), nullable=True),
        sa.Column("check_out_liveness_score", sa.Float(), nullable=True),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(["attendance_id"], ["attendances.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["employee_id"], ["employees.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("attendance_id", "session_number", name="uq_attendance_session_number"),
        sa.CheckConstraint(
            "check_out_time IS NULL OR check_out_time >= check_in_time",
            name="ck_attendance_session_chronology",
        ),
    )

    op.create_index(
        "ix_attendance_sessions_attendance_id",
        "attendance_sessions",
        ["attendance_id"],
        unique=False,
    )
    op.create_index(
        "ix_attendance_sessions_employee_id",
        "attendance_sessions",
        ["employee_id"],
        unique=False,
    )
    op.create_index(
        "ix_attendance_sessions_company_id",
        "attendance_sessions",
        ["company_id"],
        unique=False,
    )
    op.create_index(
        "uq_attendance_sessions_open_session",
        "attendance_sessions",
        ["attendance_id"],
        unique=True,
        postgresql_where=sa.text("check_out_time IS NULL"),
    )

    # Backfill existing attendances into attendance_sessions as session_number = 1
    op.execute(
        """
        INSERT INTO attendance_sessions (
            id,
            attendance_id,
            company_id,
            employee_id,
            session_number,
            check_in_time,
            check_out_time,
            duration_minutes,
            check_in_latitude,
            check_in_longitude,
            check_in_location_accuracy,
            check_in_device_info,
            check_in_ip_address,
            check_in_image_url,
            check_in_face_distance,
            check_in_liveness_score,
            check_out_image_url,
            notes,
            created_at,
            updated_at
        )
        SELECT
            gen_random_uuid(),
            a.id,
            a.company_id,
            a.employee_id,
            1,
            a.check_in_time,
            a.check_out_time,
            CASE
                WHEN a.check_out_time IS NOT NULL
                THEN GREATEST(0.0, EXTRACT(EPOCH FROM (a.check_out_time - a.check_in_time)) / 60.0)
                ELSE NULL
            END,
            a.latitude,
            a.longitude,
            a.location_accuracy,
            a.device_info,
            a.ip_address,
            COALESCE(a.captured_face_url, a.face_image_url),
            a.face_distance,
            a.liveness_score,
            a.checkout_image_url,
            a.notes,
            a.created_at,
            a.updated_at
        FROM attendances a
        WHERE NOT EXISTS (
            SELECT 1 FROM attendance_sessions s WHERE s.attendance_id = a.id
        )
        """
    )


def downgrade() -> None:
    op.drop_index("uq_attendance_sessions_open_session", table_name="attendance_sessions")
    op.drop_index("ix_attendance_sessions_company_id", table_name="attendance_sessions")
    op.drop_index("ix_attendance_sessions_employee_id", table_name="attendance_sessions")
    op.drop_index("ix_attendance_sessions_attendance_id", table_name="attendance_sessions")
    op.drop_table("attendance_sessions")
