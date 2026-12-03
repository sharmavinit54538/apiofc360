"""Harden shifts, rosters, and holidays schema with constraints, versioning, and audit tables.

Revision ID: a8f1c2d3e4b5
Revises: f3a4b5c6d7e8
Create Date: 2026-12-03 20:15:00.000000

Non-destructive, idempotent upgrade and reversible downgrade:
- Adds effective-dated shift versioning (`shift_versions`) and backfills v1 for existing shifts.
- Enforces single active default shift per company and single open assignment per employee.
- Adds roster plan/entry concurrency versions, authoritative published-entry uniqueness,
  override metadata, approval/rejection fields, and `shift_plan_revisions` history table.
- Hardens `holiday_calendar` scope columns (`branch_id`, `country`, `state`, `department`),
  `is_optional`, archival columns, audit fields, partial unique indexes (handling NULLs safely),
  and creates `employee_optional_holiday_selections`.
- Adds nullable work-location `timezone` to `branches` and `office_locations`.
- Checks for pre-existing duplicates before creating unique indexes without deleting data.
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
    constraint_exists,
    safe_add_column,
    safe_create_foreign_key,
    safe_create_index,
    safe_create_table,
    safe_create_unique_constraint,
    safe_drop_column,
    safe_drop_constraint,
    safe_drop_index,
    safe_drop_table,
    table_exists,
)

revision: str = "a8f1c2d3e4b5"
down_revision: Union[str, None] = "f3a4b5c6d7e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ensure_no_duplicates(bind, check_sql: str, label: str) -> None:
    """Fail cleanly with an actionable preflight error if duplicate data blocks unique index creation."""
    count = bind.execute(sa.text(f"SELECT COUNT(*) FROM ({check_sql}) dup")).scalar() or 0
    if count > 0:
        raise RuntimeError(
            f"Migration preflight failed for {label}: found {count} conflicting group(s). "
            "Run `python -m scripts.preflight_attendance_hardening` to inspect and resolve duplicates "
            "before applying this migration."
        )


def _safe_create_check(table_name: str, constraint_name: str, condition: str) -> None:
    bind = op.get_bind()
    if table_exists(table_name, bind=bind) and not constraint_exists(table_name, constraint_name, bind=bind):
        op.create_check_constraint(constraint_name, table_name, condition)


def upgrade() -> None:
    bind = op.get_bind()

    # 1. Branch & OfficeLocation optional IANA timezones
    safe_add_column("branches", sa.Column("timezone", sa.String(length=50), nullable=True))
    safe_add_column("office_locations", sa.Column("timezone", sa.String(length=50), nullable=True))

    # 2. Holiday Calendar hardening
    safe_add_column("holiday_calendar", sa.Column("branch_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("holiday_calendar", sa.Column("country", sa.String(length=100), nullable=True))
    safe_add_column("holiday_calendar", sa.Column("state", sa.String(length=100), nullable=True))
    safe_add_column("holiday_calendar", sa.Column("department", sa.String(length=100), nullable=True))
    safe_add_column(
        "holiday_calendar",
        sa.Column("is_optional", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    safe_add_column(
        "holiday_calendar",
        sa.Column("is_archived", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    safe_add_column("holiday_calendar", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("holiday_calendar", sa.Column("archived_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("holiday_calendar", sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column(
        "holiday_calendar",
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    safe_create_foreign_key(
        "fk_holiday_calendar_branch_id_branches",
        "holiday_calendar",
        "branches",
        ["branch_id"],
        ["id"],
        ondelete="SET NULL",
    )
    safe_create_foreign_key(
        "fk_holiday_calendar_archived_by_users",
        "holiday_calendar",
        "users",
        ["archived_by"],
        ["id"],
        ondelete="SET NULL",
    )
    safe_create_foreign_key(
        "fk_holiday_calendar_created_by_users",
        "holiday_calendar",
        "users",
        ["created_by"],
        ["id"],
        ondelete="SET NULL",
    )

    # Normalize blank branch names to NULL before applying branch check and unique indexes
    if table_exists("holiday_calendar", bind=bind):
        op.execute(
            sa.text(
                "UPDATE holiday_calendar SET branch = NULL "
                "WHERE branch IS NOT NULL AND length(trim(branch)) = 0"
            )
        )
        _safe_create_check(
            "holiday_calendar",
            "ck_holiday_calendar_ck_holiday_branch_nonempty",
            "branch IS NULL OR length(trim(branch)) > 0",
        )

    safe_create_index("ix_holiday_company_branch_id", "holiday_calendar", ["company_id", "branch_id"])
    safe_create_index("ix_holiday_company_archived", "holiday_calendar", ["company_id", "is_archived"])

    # Drop legacy nullable-branch unique constraint and replace with NULL-safe partial unique indexes
    safe_drop_constraint("uq_holiday_company_date_branch", "holiday_calendar", "unique")

    if table_exists("holiday_calendar", bind=bind):
        _ensure_no_duplicates(
            bind,
            """
            SELECT company_id, holiday_date
            FROM holiday_calendar
            WHERE branch_id IS NULL AND branch IS NULL AND country IS NULL
              AND state IS NULL AND department IS NULL AND is_archived = false
            GROUP BY company_id, holiday_date
            HAVING COUNT(*) > 1
            """,
            "holiday_calendar (company-wide)",
        )
        _ensure_no_duplicates(
            bind,
            """
            SELECT company_id, holiday_date, branch_id
            FROM holiday_calendar
            WHERE branch_id IS NOT NULL AND department IS NULL AND is_archived = false
            GROUP BY company_id, holiday_date, branch_id
            HAVING COUNT(*) > 1
            """,
            "holiday_calendar (branch_id)",
        )
        _ensure_no_duplicates(
            bind,
            """
            SELECT company_id, holiday_date, branch
            FROM holiday_calendar
            WHERE branch IS NOT NULL AND branch_id IS NULL AND department IS NULL AND is_archived = false
            GROUP BY company_id, holiday_date, branch
            HAVING COUNT(*) > 1
            """,
            "holiday_calendar (branch name)",
        )

    safe_create_index(
        "uq_holiday_company_wide_active",
        "holiday_calendar",
        ["company_id", "holiday_date"],
        unique=True,
        postgresql_where="branch_id IS NULL AND branch IS NULL AND country IS NULL AND state IS NULL AND department IS NULL AND is_archived = false",
    )
    safe_create_index(
        "uq_holiday_branch_id_active",
        "holiday_calendar",
        ["company_id", "holiday_date", "branch_id"],
        unique=True,
        postgresql_where="branch_id IS NOT NULL AND department IS NULL AND is_archived = false",
    )
    safe_create_index(
        "uq_holiday_branch_name_active",
        "holiday_calendar",
        ["company_id", "holiday_date", "branch"],
        unique=True,
        postgresql_where="branch IS NOT NULL AND branch_id IS NULL AND department IS NULL AND is_archived = false",
    )
    safe_create_index(
        "uq_holiday_country_active",
        "holiday_calendar",
        ["company_id", "holiday_date", "country"],
        unique=True,
        postgresql_where="country IS NOT NULL AND state IS NULL AND branch_id IS NULL AND branch IS NULL AND department IS NULL AND is_archived = false",
    )
    safe_create_index(
        "uq_holiday_state_active",
        "holiday_calendar",
        ["company_id", "holiday_date", "state"],
        unique=True,
        postgresql_where="state IS NOT NULL AND branch_id IS NULL AND branch IS NULL AND department IS NULL AND is_archived = false",
    )
    safe_create_index(
        "uq_holiday_department_active",
        "holiday_calendar",
        ["company_id", "holiday_date", "department"],
        unique=True,
        postgresql_where="department IS NOT NULL AND branch_id IS NULL AND branch IS NULL AND state IS NULL AND is_archived = false",
    )

    # 3. Employee Optional Holiday Selections
    safe_create_table(
        "employee_optional_holiday_selections",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("holiday_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("holiday_year", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False, server_default=sa.text("'PENDING'")),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("selected_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("reviewed_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("review_note", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_employee_optional_holiday_selections"),
            sa.UniqueConstraint("company_id", "employee_id", "holiday_id", name="uq_opt_holiday_emp_holiday"),
            sa.CheckConstraint(
                "status IN ('PENDING', 'APPROVED', 'REJECTED', 'CANCELLED')",
                name="ck_employee_optional_holiday_selections_ck_opt_holiday_status_valid",
            ),
            sa.ForeignKeyConstraint(
                ["company_id"], ["companies.id"], name="fk_employee_optional_holiday_selections_company_id_companies", ondelete="CASCADE"
            ),
            sa.ForeignKeyConstraint(
                ["employee_id"], ["employees.id"], name="fk_employee_optional_holiday_selections_employee_id_employees", ondelete="CASCADE"
            ),
            sa.ForeignKeyConstraint(
                ["holiday_id"], ["holiday_calendar.id"], name="fk_employee_optional_holiday_selections_holiday_id_holiday_calendar", ondelete="CASCADE"
            ),
            sa.ForeignKeyConstraint(
                ["selected_by"], ["users.id"], name="fk_employee_optional_holiday_selections_selected_by_users", ondelete="SET NULL"
            ),
            sa.ForeignKeyConstraint(
                ["reviewed_by"], ["users.id"], name="fk_employee_optional_holiday_selections_reviewed_by_users", ondelete="SET NULL"
            ),
        ],
    )
    safe_create_index(
        "ix_opt_holiday_company_emp_year",
        "employee_optional_holiday_selections",
        ["company_id", "employee_id", "holiday_year"],
    )
    safe_create_index(
        "ix_opt_holiday_company_status",
        "employee_optional_holiday_selections",
        ["company_id", "status"],
    )

    # 4. Shifts, ShiftVersions, Assignments, ChangeRequests
    safe_add_column("shifts", sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")))
    safe_add_column("shifts", sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shifts", sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_create_foreign_key("fk_shifts_created_by_users", "shifts", "users", ["created_by"], ["id"], ondelete="SET NULL")
    safe_create_foreign_key("fk_shifts_updated_by_users", "shifts", "users", ["updated_by"], ["id"], ondelete="SET NULL")

    if table_exists("shifts", bind=bind):
        _ensure_no_duplicates(
            bind,
            """
            SELECT company_id
            FROM shifts
            WHERE is_default = true AND is_active = true AND deleted_at IS NULL
            GROUP BY company_id
            HAVING COUNT(*) > 1
            """,
            "shifts (multiple active default shifts per company)",
        )

    safe_create_index(
        "uq_shifts_one_active_default",
        "shifts",
        ["company_id"],
        unique=True,
        postgresql_where="is_default = true AND is_active = true AND deleted_at IS NULL",
    )

    safe_create_table(
        "shift_versions",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("shift_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("version_number", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("effective_from", sa.Date(), nullable=False),
            sa.Column("effective_to", sa.Date(), nullable=True),
            sa.Column("code", sa.String(length=20), nullable=False),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("start_time", sa.Time(), nullable=False),
            sa.Column("end_time", sa.Time(), nullable=False),
            sa.Column("is_overnight", sa.Boolean(), nullable=False),
            sa.Column("duration_minutes", sa.Integer(), nullable=False),
            sa.Column("grace_period_minutes", sa.Integer(), nullable=False),
            sa.Column("break_duration_minutes", sa.Integer(), nullable=False),
            sa.Column("work_hours", sa.Numeric(precision=4, scale=2), nullable=False),
            sa.Column("is_night_shift", sa.Boolean(), nullable=False),
            sa.Column("night_premium_percent", sa.Numeric(precision=5, scale=2), nullable=False),
            sa.Column("working_days", sa.JSON(), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False),
            sa.Column("change_reason", sa.Text(), nullable=True),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_shift_versions"),
            sa.UniqueConstraint("shift_id", "version_number", name="uq_shift_versions_shift_ver"),
            sa.CheckConstraint(
                "effective_to IS NULL OR effective_to >= effective_from",
                name="ck_shift_versions_ck_shift_versions_dates",
            ),
            sa.CheckConstraint("start_time <> end_time", name="ck_shift_versions_ck_shift_versions_start_ne_end"),
            sa.CheckConstraint(
                "grace_period_minutes >= 0 AND grace_period_minutes <= 120",
                name="ck_shift_versions_ck_shift_versions_grace",
            ),
            sa.CheckConstraint(
                "break_duration_minutes >= 0 AND break_duration_minutes <= 180",
                name="ck_shift_versions_ck_shift_versions_break",
            ),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_shift_versions_company_id_companies", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["shift_id"], ["shifts.id"], name="fk_shift_versions_shift_id_shifts", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], name="fk_shift_versions_created_by_users", ondelete="SET NULL"),
        ],
    )
    safe_create_index(
        "ix_shift_versions_company_shift_eff",
        "shift_versions",
        ["company_id", "shift_id", "effective_from"],
    )

    # Non-destructive v1 snapshot backfill for pre-existing shifts
    if table_exists("shifts", bind=bind) and table_exists("shift_versions", bind=bind):
        op.execute(
            sa.text(
                """
                INSERT INTO shift_versions (
                    id, company_id, shift_id, version_number, effective_from, effective_to,
                    code, name, start_time, end_time, is_overnight, duration_minutes,
                    grace_period_minutes, break_duration_minutes, work_hours,
                    is_night_shift, night_premium_percent, working_days, is_active,
                    change_reason, created_at
                )
                SELECT
                    s.id, s.company_id, s.id, COALESCE(s.version, 1), DATE '1970-01-01', NULL,
                    s.code, s.name, s.start_time, s.end_time, s.is_overnight, s.duration_minutes,
                    s.grace_period_minutes, s.break_duration_minutes, s.work_hours,
                    s.is_night_shift, s.night_premium_percent, s.working_days, s.is_active,
                    'Initial snapshot backfilled by migration', s.created_at
                FROM shifts s
                WHERE NOT EXISTS (
                    SELECT 1 FROM shift_versions sv WHERE sv.shift_id = s.id
                )
                """
            )
        )

    safe_add_column(
        "employee_shift_assignments",
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    if table_exists("employee_shift_assignments", bind=bind):
        _safe_create_check(
            "employee_shift_assignments",
            "ck_employee_shift_assignments_ck_emp_shift_assign_dates",
            "effective_to IS NULL OR effective_to >= effective_from",
        )
        _ensure_no_duplicates(
            bind,
            """
            SELECT company_id, employee_id
            FROM employee_shift_assignments
            WHERE effective_to IS NULL
            GROUP BY company_id, employee_id
            HAVING COUNT(*) > 1
            """,
            "employee_shift_assignments (multiple open assignments per employee)",
        )
    safe_create_index(
        "uq_emp_shift_assign_one_open",
        "employee_shift_assignments",
        ["company_id", "employee_id"],
        unique=True,
        postgresql_where="effective_to IS NULL",
    )

    safe_add_column("shift_change_requests", sa.Column("end_date", sa.Date(), nullable=True))
    safe_add_column(
        "shift_change_requests", sa.Column("target_roster_entry_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    safe_add_column(
        "shift_change_requests", sa.Column("applied_assignment_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    safe_create_foreign_key(
        "fk_shift_change_requests_target_roster_entry_id_shift_p_bb41",
        "shift_change_requests",
        "shift_plan_entries",
        ["target_roster_entry_id"],
        ["id"],
        ondelete="SET NULL",
    )
    safe_create_foreign_key(
        "fk_shift_change_requests_applied_assignment_id_employee_37e9",
        "shift_change_requests",
        "employee_shift_assignments",
        ["applied_assignment_id"],
        ["id"],
        ondelete="SET NULL",
    )
    if table_exists("shift_change_requests", bind=bind):
        _safe_create_check(
            "shift_change_requests",
            "ck_shift_change_requests_ck_shift_change_req_dates",
            "end_date IS NULL OR end_date >= effective_date",
        )

    # 5. Rosters (`shift_plans`, `shift_plan_entries`, `shift_plan_revisions`)
    safe_add_column("shift_plans", sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")))
    safe_add_column(
        "shift_plans", sa.Column("allow_split_shifts", sa.Boolean(), nullable=False, server_default=sa.text("false"))
    )
    safe_add_column("shift_plans", sa.Column("archived_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column(
        "shift_plans",
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    safe_create_foreign_key(
        "fk_shift_plans_archived_by_users", "shift_plans", "users", ["archived_by"], ["id"], ondelete="SET NULL"
    )
    safe_create_foreign_key(
        "fk_shift_plans_updated_by_users", "shift_plans", "users", ["updated_by"], ["id"], ondelete="SET NULL"
    )

    safe_add_column("shift_plan_entries", sa.Column("break_duration_minutes", sa.Integer(), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("work_location", sa.String(length=150), nullable=True))
    safe_add_column(
        "shift_plan_entries",
        sa.Column("is_published_active", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    safe_add_column(
        "shift_plan_entries",
        sa.Column("is_override", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    safe_add_column("shift_plan_entries", sa.Column("override_reason", sa.Text(), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")))
    safe_add_column("shift_plan_entries", sa.Column("approved_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("rejected_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("rejection_reason", sa.Text(), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column(
        "shift_plan_entries",
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    safe_add_column(
        "shift_plan_entries",
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    safe_create_foreign_key(
        "fk_shift_plan_entries_approved_by_users",
        "shift_plan_entries",
        "users",
        ["approved_by"],
        ["id"],
        ondelete="SET NULL",
    )
    safe_create_foreign_key(
        "fk_shift_plan_entries_rejected_by_users",
        "shift_plan_entries",
        "users",
        ["rejected_by"],
        ["id"],
        ondelete="SET NULL",
    )
    safe_create_foreign_key(
        "fk_shift_plan_entries_created_by_users",
        "shift_plan_entries",
        "users",
        ["created_by"],
        ["id"],
        ondelete="SET NULL",
    )
    safe_create_foreign_key(
        "fk_shift_plan_entries_updated_by_users",
        "shift_plan_entries",
        "users",
        ["updated_by"],
        ["id"],
        ondelete="SET NULL",
    )
    if table_exists("shift_plan_entries", bind=bind):
        _safe_create_check(
            "shift_plan_entries",
            "ck_shift_plan_entries_ck_shift_plan_entry_break",
            "break_duration_minutes IS NULL OR (break_duration_minutes >= 0 AND break_duration_minutes <= 180)",
        )
        # Backfill authoritative active published flag only once per (company, employee, date)
        # choosing latest published plan non-destructively without deleting rows.
        op.execute(
            sa.text(
                """
                WITH ranked AS (
                    SELECT spe.id,
                           ROW_NUMBER() OVER (
                               PARTITION BY spe.company_id, spe.employee_id, spe.shift_date
                               ORDER BY sp.published_at DESC NULLS LAST, sp.created_at DESC, spe.id DESC
                           ) AS rn
                    FROM shift_plan_entries spe
                    JOIN shift_plans sp ON sp.id = spe.plan_id
                    WHERE sp.status::text = 'PUBLISHED'
                      AND spe.approval_status::text = 'APPROVED'
                )
                UPDATE shift_plan_entries
                SET is_published_active = true
                FROM ranked
                WHERE shift_plan_entries.id = ranked.id AND ranked.rn = 1
                """
            )
        )
    safe_create_index(
        "uq_shift_plan_entry_authoritative",
        "shift_plan_entries",
        ["company_id", "employee_id", "shift_date"],
        unique=True,
        postgresql_where="is_published_active = true",
    )

    safe_create_table(
        "shift_plan_revisions",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("plan_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("entry_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("revision_number", sa.Integer(), nullable=False),
            sa.Column("action", sa.String(length=40), nullable=False),
            sa.Column("actor_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("previous_data", sa.JSON(), nullable=True),
            sa.Column("new_data", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_shift_plan_revisions"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_shift_plan_revisions_company_id_companies", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["plan_id"], ["shift_plans.id"], name="fk_shift_plan_revisions_plan_id_shift_plans", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["actor_id"], ["users.id"], name="fk_shift_plan_revisions_actor_id_users", ondelete="SET NULL"),
        ],
    )
    safe_create_index("ix_shift_plan_rev_company_plan", "shift_plan_revisions", ["company_id", "plan_id"])
    safe_create_index("ix_shift_plan_rev_entry_id", "shift_plan_revisions", ["entry_id"])


def downgrade() -> None:
    safe_drop_index("ix_shift_plan_rev_entry_id", "shift_plan_revisions")
    safe_drop_index("ix_shift_plan_rev_company_plan", "shift_plan_revisions")
    safe_drop_table("shift_plan_revisions")

    safe_drop_index("uq_shift_plan_entry_authoritative", "shift_plan_entries")
    safe_drop_constraint("ck_shift_plan_entries_ck_shift_plan_entry_break", "shift_plan_entries", "check")
    safe_drop_constraint("fk_shift_plan_entries_updated_by_users", "shift_plan_entries", "foreignkey")
    safe_drop_constraint("fk_shift_plan_entries_created_by_users", "shift_plan_entries", "foreignkey")
    safe_drop_constraint("fk_shift_plan_entries_rejected_by_users", "shift_plan_entries", "foreignkey")
    safe_drop_constraint("fk_shift_plan_entries_approved_by_users", "shift_plan_entries", "foreignkey")
    for col in (
        "updated_at",
        "created_at",
        "updated_by",
        "created_by",
        "rejection_reason",
        "rejected_by",
        "approved_at",
        "approved_by",
        "version",
        "override_reason",
        "is_override",
        "is_published_active",
        "work_location",
        "break_duration_minutes",
    ):
        safe_drop_column("shift_plan_entries", col)

    safe_drop_constraint("fk_shift_plans_updated_by_users", "shift_plans", "foreignkey")
    safe_drop_constraint("fk_shift_plans_archived_by_users", "shift_plans", "foreignkey")
    for col in ("updated_at", "updated_by", "archived_at", "archived_by", "allow_split_shifts", "version"):
        safe_drop_column("shift_plans", col)

    safe_drop_constraint("ck_shift_change_requests_ck_shift_change_req_dates", "shift_change_requests", "check")
    safe_drop_constraint("fk_shift_change_requests_applied_assignment_id_employee_37e9", "shift_change_requests", "foreignkey")
    safe_drop_constraint("fk_shift_change_requests_target_roster_entry_id_shift_p_bb41", "shift_change_requests", "foreignkey")
    for col in ("applied_assignment_id", "target_roster_entry_id", "end_date"):
        safe_drop_column("shift_change_requests", col)

    safe_drop_index("uq_emp_shift_assign_one_open", "employee_shift_assignments")
    safe_drop_constraint("ck_employee_shift_assignments_ck_emp_shift_assign_dates", "employee_shift_assignments", "check")
    safe_drop_column("employee_shift_assignments", "updated_at")

    safe_drop_index("ix_shift_versions_company_shift_eff", "shift_versions")
    safe_drop_table("shift_versions")

    safe_drop_index("uq_shifts_one_active_default", "shifts")
    safe_drop_constraint("fk_shifts_updated_by_users", "shifts", "foreignkey")
    safe_drop_constraint("fk_shifts_created_by_users", "shifts", "foreignkey")
    for col in ("updated_by", "created_by", "version"):
        safe_drop_column("shifts", col)

    safe_drop_index("ix_opt_holiday_company_status", "employee_optional_holiday_selections")
    safe_drop_index("ix_opt_holiday_company_emp_year", "employee_optional_holiday_selections")
    safe_drop_table("employee_optional_holiday_selections")

    for idx in (
        "uq_holiday_department_active",
        "uq_holiday_state_active",
        "uq_holiday_country_active",
        "uq_holiday_branch_name_active",
        "uq_holiday_branch_id_active",
        "uq_holiday_company_wide_active",
        "ix_holiday_company_archived",
        "ix_holiday_company_branch_id",
    ):
        safe_drop_index(idx, "holiday_calendar")
    safe_drop_constraint("ck_holiday_calendar_ck_holiday_branch_nonempty", "holiday_calendar", "check")
    safe_create_unique_constraint("uq_holiday_company_date_branch", "holiday_calendar", ["company_id", "holiday_date", "branch"])
    safe_drop_constraint("fk_holiday_calendar_created_by_users", "holiday_calendar", "foreignkey")
    safe_drop_constraint("fk_holiday_calendar_archived_by_users", "holiday_calendar", "foreignkey")
    safe_drop_constraint("fk_holiday_calendar_branch_id_branches", "holiday_calendar", "foreignkey")
    for col in (
        "updated_at",
        "created_by",
        "archived_by",
        "archived_at",
        "is_archived",
        "is_optional",
        "department",
        "state",
        "country",
        "branch_id",
    ):
        safe_drop_column("holiday_calendar", col)

    safe_drop_column("office_locations", "timezone")
    safe_drop_column("branches", "timezone")
