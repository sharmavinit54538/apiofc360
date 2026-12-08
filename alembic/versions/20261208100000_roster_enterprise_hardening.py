"""Enterprise Roster Management hardening: policies, weekly offs, staffing, swaps, rotations, templates, audit & PG overlap guards.

Revision ID: 20261208100000
Revises: 20261207110000
Create Date: 2026-12-08 10:00:00.000000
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

revision: str = "20261208100000"
down_revision: Union[str, None] = "20261207110000"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _safe_create_check(table_name: str, full_constraint_name: str, condition: str) -> None:
    bind = op.get_bind()
    if table_exists(table_name, bind=bind) and not constraint_exists(table_name, full_constraint_name, bind=bind):
        op.execute(sa.text(f"ALTER TABLE {table_name} ADD CONSTRAINT {full_constraint_name} CHECK ({condition})"))


def _ensure_btree_gist(bind) -> bool:
    """Attempt to enable PostgreSQL btree_gist extension cleanly without aborting outer tx on insufficient privileges."""
    if bind.dialect.name != "postgresql":
        return False
    already = bind.execute(sa.text("SELECT 1 FROM pg_extension WHERE extname = 'btree_gist'")).scalar()
    if already:
        return True
    try:
        bind.execute(sa.text("SAVEPOINT sp_btree_gist"))
        bind.execute(sa.text("CREATE EXTENSION IF NOT EXISTS btree_gist"))
        bind.execute(sa.text("RELEASE SAVEPOINT sp_btree_gist"))
        return True
    except Exception:
        try:
            bind.execute(sa.text("ROLLBACK TO SAVEPOINT sp_btree_gist"))
        except Exception:
            pass
        return False


def upgrade() -> None:
    bind = op.get_bind()

    # 1. Extend ShiftPlanStatus PostgreSQL enum with SUBMITTED, APPROVED, LOCKED, REVISED
    if bind.dialect.name == "postgresql" and table_exists("shift_plans", bind=bind):
        enum_type_name = bind.execute(
            sa.text(
                "SELECT udt_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'shift_plans' AND column_name = 'status'"
            )
        ).scalar()
        if enum_type_name and enum_type_name not in ("varchar", "text"):
            is_enum = bind.execute(
                sa.text("SELECT 1 FROM pg_type WHERE typname = :t AND typtype = 'e'"),
                {"t": enum_type_name},
            ).scalar()
            if is_enum:
                with op.get_context().autocommit_block():
                    for val in ("SUBMITTED", "APPROVED", "LOCKED", "REVISED"):
                        op.execute(sa.text(f'ALTER TYPE "{enum_type_name}" ADD VALUE IF NOT EXISTS \'{val}\''))

    # 2. Employee timezone override (R02)
    safe_add_column("employees", sa.Column("timezone", sa.String(length=50), nullable=True))

    # 3. Create new cohesive roster domain tables first so FKs from existing tables resolve cleanly
    safe_create_table(
        "roster_policies",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("branch_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("department_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("policy_name", sa.String(length=120), nullable=False, server_default=sa.text("'Default Roster Policy'")),
            sa.Column("shift_resolution_precedence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("default_weekly_off_days", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("weekly_off_mode", sa.String(length=30), nullable=False, server_default=sa.text("'FIXED'")),
            sa.Column("allow_split_shifts", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("min_split_gap_minutes", sa.Integer(), nullable=False, server_default=sa.text("60")),
            sa.Column("leave_conflict_mode", sa.String(length=30), nullable=False, server_default=sa.text("'BLOCK'")),
            sa.Column("post_publish_leave_action", sa.String(length=30), nullable=False, server_default=sa.text("'MARK_ON_LEAVE'")),
            sa.Column("holiday_work_policy", sa.String(length=30), nullable=False, server_default=sa.text("'COMP_OFF'")),
            sa.Column("allow_shift_swaps", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("swap_requires_peer_consent", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("swap_requires_manager_approval", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("min_rest_hours_between_shifts", sa.Numeric(precision=5, scale=2), nullable=True),
            sa.Column("max_daily_hours", sa.Numeric(precision=5, scale=2), nullable=True),
            sa.Column("max_weekly_hours", sa.Numeric(precision=6, scale=2), nullable=True),
            sa.Column("max_consecutive_working_days", sa.Integer(), nullable=True),
            sa.Column("allow_compliance_exception_override", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("enforce_min_staffing_on_publish", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("eligible_employment_types", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("ot_calculation_mode", sa.String(length=30), nullable=False, server_default=sa.text("'NET_HOURS'")),
            sa.Column("require_ot_approval_for_payroll", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("weekend_ot_multiplier", sa.Numeric(precision=5, scale=2), nullable=True),
            sa.Column("holiday_ot_multiplier", sa.Numeric(precision=5, scale=2), nullable=True),
            sa.Column("night_premium_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("night_window_start", sa.Time(), nullable=True),
            sa.Column("night_window_end", sa.Time(), nullable=True),
            sa.Column("night_premium_calculation", sa.String(length=30), nullable=False, server_default=sa.text("'PERCENT_OF_BASIC'")),
            sa.Column("night_premium_rounding", sa.String(length=20), nullable=False, server_default=sa.text("'HALF_UP'")),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_roster_policies"),
            sa.CheckConstraint("weekly_off_mode IN ('FIXED', 'ROTATING', 'EMPLOYEE_SPECIFIC')", name="ck_roster_policies_weekly_off_mode"),
            sa.CheckConstraint("leave_conflict_mode IN ('BLOCK', 'AUTO_REPLACE', 'FLAG_FOR_REVIEW')", name="ck_roster_policies_leave_conflict_mode"),
            sa.CheckConstraint("post_publish_leave_action IN ('MARK_ON_LEAVE', 'REVOKE_ROSTER_ENTRY', 'FLAG_CONFLICT')", name="ck_roster_policies_post_publish_leave_action"),
            sa.CheckConstraint("holiday_work_policy IN ('BLOCK', 'COMP_OFF', 'OVERTIME', 'ALLOW_WITH_PREMIUM')", name="ck_roster_policies_holiday_work_policy"),
            sa.CheckConstraint("min_split_gap_minutes >= 0 AND min_split_gap_minutes <= 720", name="ck_roster_policies_split_gap_bounds"),
            sa.CheckConstraint("min_rest_hours_between_shifts IS NULL OR min_rest_hours_between_shifts >= 0", name="ck_roster_policies_min_rest_nonneg"),
            sa.CheckConstraint("max_daily_hours IS NULL OR max_daily_hours > 0", name="ck_roster_policies_max_daily_pos"),
            sa.CheckConstraint("max_weekly_hours IS NULL OR max_weekly_hours > 0", name="ck_roster_policies_max_weekly_pos"),
            sa.CheckConstraint("max_consecutive_working_days IS NULL OR max_consecutive_working_days >= 1", name="ck_roster_policies_max_consec_pos"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_roster_policies_company_id_companies", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["branch_id"], ["branches.id"], name="fk_roster_policies_branch_id_branches", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["department_id"], ["departments.id"], name="fk_roster_policies_department_id_departments", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["updated_by"], ["users.id"], name="fk_roster_policies_updated_by_users", ondelete="SET NULL"),
        ],
    )
    safe_create_index("ix_roster_policies_company_active", "roster_policies", ["company_id", "is_active"])
    safe_create_index("uq_roster_policy_org_active", "roster_policies", ["company_id"], unique=True, postgresql_where="branch_id IS NULL AND department_id IS NULL AND is_active = true")
    safe_create_index("uq_roster_policy_branch_active", "roster_policies", ["company_id", "branch_id"], unique=True, postgresql_where="branch_id IS NOT NULL AND department_id IS NULL AND is_active = true")
    safe_create_index("uq_roster_policy_dept_active", "roster_policies", ["company_id", "department_id"], unique=True, postgresql_where="department_id IS NOT NULL AND branch_id IS NULL AND is_active = true")
    safe_create_index("uq_roster_policy_branch_dept_active", "roster_policies", ["company_id", "branch_id", "department_id"], unique=True, postgresql_where="branch_id IS NOT NULL AND department_id IS NOT NULL AND is_active = true")

    safe_create_table(
        "employee_weekly_off_schedules",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("effective_from", sa.Date(), nullable=False),
            sa.Column("effective_to", sa.Date(), nullable=True),
            sa.Column("pattern_type", sa.String(length=30), nullable=False, server_default=sa.text("'FIXED'")),
            sa.Column("weekly_off_days", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("cycle_weeks", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("rotation_config", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_employee_weekly_off_schedules"),
            sa.CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="ck_employee_weekly_off_schedules_dates"),
            sa.CheckConstraint("pattern_type IN ('FIXED', 'ALTERNATING_WEEKS', 'ROTATING_CYCLE')", name="ck_employee_weekly_off_schedules_pattern_type"),
            sa.CheckConstraint("cycle_weeks >= 1", name="ck_employee_weekly_off_schedules_cycle_weeks_pos"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_emp_weekly_off_comp_id", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["employee_id"], ["employees.id"], name="fk_emp_weekly_off_emp_id", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], name="fk_emp_weekly_off_created_by", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["updated_by"], ["users.id"], name="fk_emp_weekly_off_updated_by", ondelete="SET NULL"),
        ],
    )
    safe_create_index("ix_emp_weekly_off_comp_emp_eff", "employee_weekly_off_schedules", ["company_id", "employee_id", "effective_from"])
    safe_create_index("uq_emp_weekly_off_open", "employee_weekly_off_schedules", ["company_id", "employee_id"], unique=True, postgresql_where="effective_to IS NULL AND is_active = true")

    safe_create_table(
        "roster_staffing_rules",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("department", sa.String(length=100), nullable=True),
            sa.Column("department_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("branch_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("designation", sa.String(length=100), nullable=True),
            sa.Column("shift_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("day_of_week", sa.Integer(), nullable=True),
            sa.Column("min_staff", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("max_staff", sa.Integer(), nullable=True),
            sa.Column("target_staff", sa.Integer(), nullable=True),
            sa.Column("block_on_breach", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_roster_staffing_rules"),
            sa.CheckConstraint("min_staff >= 0", name="ck_roster_staffing_rules_min_nonneg"),
            sa.CheckConstraint("max_staff IS NULL OR max_staff >= min_staff", name="ck_roster_staffing_rules_max_ge_min"),
            sa.CheckConstraint("day_of_week IS NULL OR (day_of_week >= 0 AND day_of_week <= 6)", name="ck_roster_staffing_rules_dow_bounds"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_roster_staffing_comp", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["department_id"], ["departments.id"], name="fk_roster_staffing_dept", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["branch_id"], ["branches.id"], name="fk_roster_staffing_branch", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["shift_id"], ["shifts.id"], name="fk_roster_staffing_shift", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], name="fk_roster_staffing_created", ondelete="SET NULL"),
        ],
    )
    safe_create_index("ix_roster_staffing_company_active", "roster_staffing_rules", ["company_id", "is_active"])

    safe_create_table(
        "shift_rotation_patterns",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column("code", sa.String(length=40), nullable=False),
            sa.Column("rotation_type", sa.String(length=20), nullable=False, server_default=sa.text("'WEEKLY'")),
            sa.Column("cycle_length_days", sa.Integer(), nullable=False),
            sa.Column("sequence_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_shift_rotation_patterns"),
            sa.UniqueConstraint("company_id", "code", name="uq_shift_rot_pattern_company_code"),
            sa.CheckConstraint("rotation_type IN ('DAILY', 'WEEKLY', 'CUSTOM')", name="ck_shift_rotation_patterns_rotation_type"),
            sa.CheckConstraint("cycle_length_days >= 1", name="ck_shift_rotation_patterns_cycle_length_pos"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_shift_rot_pat_comp", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], name="fk_shift_rot_pat_created", ondelete="SET NULL"),
        ],
    )
    safe_create_index("ix_shift_rot_patterns_company_active", "shift_rotation_patterns", ["company_id", "is_active"])

    safe_create_table(
        "shift_rotation_assignments",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("pattern_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("start_date", sa.Date(), nullable=False),
            sa.Column("end_date", sa.Date(), nullable=True),
            sa.Column("offset_days", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_shift_rotation_assignments"),
            sa.CheckConstraint("end_date IS NULL OR end_date >= start_date", name="ck_shift_rotation_assignments_dates"),
            sa.CheckConstraint("offset_days >= 0", name="ck_shift_rotation_assignments_offset_nonneg"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_shift_rot_assign_comp", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["pattern_id"], ["shift_rotation_patterns.id"], name="fk_shift_rot_assign_pat", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["employee_id"], ["employees.id"], name="fk_shift_rot_assign_emp", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], name="fk_shift_rot_assign_created", ondelete="SET NULL"),
        ],
    )
    safe_create_index("ix_shift_rot_assign_comp_emp", "shift_rotation_assignments", ["company_id", "employee_id", "start_date"])
    safe_create_index("uq_shift_rot_assign_open", "shift_rotation_assignments", ["company_id", "employee_id"], unique=True, postgresql_where="end_date IS NULL AND is_active = true")

    safe_create_table(
        "roster_templates",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column("code", sa.String(length=40), nullable=False),
            sa.Column("department", sa.String(length=100), nullable=True),
            sa.Column("branch_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("recurrence_type", sa.String(length=20), nullable=False, server_default=sa.text("'WEEKLY'")),
            sa.Column("effective_from", sa.Date(), nullable=False),
            sa.Column("effective_to", sa.Date(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_roster_templates"),
            sa.UniqueConstraint("company_id", "code", name="uq_roster_template_company_code"),
            sa.CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="ck_roster_templates_dates"),
            sa.CheckConstraint("recurrence_type IN ('WEEKLY', 'BIWEEKLY', 'MONTHLY', 'CUSTOM')", name="ck_roster_templates_recurrence_type"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_roster_tpl_comp", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["branch_id"], ["branches.id"], name="fk_roster_tpl_branch", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], name="fk_roster_tpl_created", ondelete="SET NULL"),
        ],
    )
    safe_create_index("ix_roster_templates_company_active", "roster_templates", ["company_id", "is_active"])

    safe_create_table(
        "roster_template_versions",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("template_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("version_number", sa.Integer(), nullable=False),
            sa.Column("effective_from", sa.Date(), nullable=False),
            sa.Column("effective_to", sa.Date(), nullable=True),
            sa.Column("pattern_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("recurrence_rule", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("exceptions_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("respect_holidays", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("respect_weekly_offs", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("change_reason", sa.Text(), nullable=True),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_roster_template_versions"),
            sa.UniqueConstraint("template_id", "version_number", name="uq_roster_template_ver_num"),
            sa.CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="ck_roster_template_versions_dates"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_roster_tpl_ver_comp", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["template_id"], ["roster_templates.id"], name="fk_roster_tpl_ver_tpl", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], name="fk_roster_tpl_ver_created", ondelete="SET NULL"),
        ],
    )
    safe_create_index("ix_roster_template_ver_comp_tpl", "roster_template_versions", ["company_id", "template_id"])

    safe_create_table(
        "shift_swap_requests",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("requester_employee_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("target_employee_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("requester_entry_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("target_entry_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("requester_shift_date", sa.Date(), nullable=False),
            sa.Column("target_shift_date", sa.Date(), nullable=False),
            sa.Column("requester_shift_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("target_shift_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("peer_consent_status", sa.String(length=20), nullable=False, server_default=sa.text("'PENDING'")),
            sa.Column("peer_responded_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("status", sa.String(length=25), nullable=False, server_default=sa.text("'PENDING_PEER'")),
            sa.Column("reviewed_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("review_note", sa.Text(), nullable=True),
            sa.Column("cancelled_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancellation_reason", sa.Text(), nullable=True),
            sa.Column("idempotency_key", sa.String(length=128), nullable=True),
            sa.Column("correlation_id", sa.String(length=128), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_shift_swap_requests"),
            sa.CheckConstraint("requester_employee_id <> target_employee_id", name="ck_shift_swap_requests_diff_employees"),
            sa.CheckConstraint("requester_entry_id <> target_entry_id", name="ck_shift_swap_requests_diff_entries"),
            sa.CheckConstraint("peer_consent_status IN ('PENDING', 'ACCEPTED', 'DECLINED', 'NOT_REQUIRED')", name="ck_shift_swap_requests_peer_consent_status"),
            sa.CheckConstraint("status IN ('PENDING_PEER', 'PENDING_APPROVAL', 'APPROVED', 'REJECTED', 'CANCELLED', 'WITHDRAWN')", name="ck_shift_swap_requests_status_valid"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_shift_swap_comp", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["requester_employee_id"], ["employees.id"], name="fk_shift_swap_req_emp", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["target_employee_id"], ["employees.id"], name="fk_shift_swap_tgt_emp", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["requester_entry_id"], ["shift_plan_entries.id"], name="fk_shift_swap_req_entry", ondelete="RESTRICT"),
            sa.ForeignKeyConstraint(["target_entry_id"], ["shift_plan_entries.id"], name="fk_shift_swap_tgt_entry", ondelete="RESTRICT"),
            sa.ForeignKeyConstraint(["requester_shift_id"], ["shifts.id"], name="fk_shift_swap_req_shift", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["target_shift_id"], ["shifts.id"], name="fk_shift_swap_tgt_shift", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["reviewed_by"], ["users.id"], name="fk_shift_swap_reviewed", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["cancelled_by"], ["users.id"], name="fk_shift_swap_cancelled", ondelete="SET NULL"),
        ],
    )
    safe_create_index("ix_shift_swap_company_status", "shift_swap_requests", ["company_id", "status"])
    safe_create_index("ix_shift_swap_req_emp", "shift_swap_requests", ["company_id", "requester_employee_id"])
    safe_create_index("ix_shift_swap_tgt_emp", "shift_swap_requests", ["company_id", "target_employee_id"])
    safe_create_index("uq_shift_swap_active_entries", "shift_swap_requests", ["company_id", "requester_entry_id", "target_entry_id"], unique=True, postgresql_where="status IN ('PENDING_PEER', 'PENDING_APPROVAL')")
    safe_create_index("uq_shift_swap_idempotency", "shift_swap_requests", ["company_id", "requester_employee_id", "idempotency_key"], unique=True, postgresql_where="idempotency_key IS NOT NULL")

    safe_create_table(
        "roster_audit_logs",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("actor_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("entity_type", sa.String(length=60), nullable=False),
            sa.Column("entity_id", sa.String(length=64), nullable=True),
            sa.Column("action", sa.String(length=64), nullable=False),
            sa.Column("previous_values", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("new_values", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("exception_type", sa.String(length=60), nullable=True),
            sa.Column("correlation_id", sa.String(length=128), nullable=True),
            sa.Column("request_id", sa.String(length=128), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_roster_audit_logs"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_roster_audit_comp", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["actor_id"], ["users.id"], name="fk_roster_audit_actor", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["employee_id"], ["employees.id"], name="fk_roster_audit_emp", ondelete="SET NULL"),
        ],
    )
    safe_create_index("ix_roster_audit_company_created", "roster_audit_logs", ["company_id", "created_at"])
    safe_create_index("ix_roster_audit_entity", "roster_audit_logs", ["company_id", "entity_type", "entity_id"])
    safe_create_index("ix_roster_audit_employee", "roster_audit_logs", ["company_id", "employee_id", "created_at"])
    safe_create_index("ix_roster_audit_correlation", "roster_audit_logs", ["correlation_id"])

    # Database trigger enforcing immutability of roster_audit_logs (R38)
    if bind.dialect.name == "postgresql":
        op.execute(sa.text("""
            CREATE OR REPLACE FUNCTION fn_roster_audit_immutable()
            RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'roster_audit_logs records are append-only and immutable';
            END;
            $$ LANGUAGE plpgsql;
        """))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_roster_audit_logs_immutable ON roster_audit_logs"))
        op.execute(sa.text("""
            CREATE TRIGGER trg_roster_audit_logs_immutable
            BEFORE UPDATE OR DELETE ON roster_audit_logs
            FOR EACH ROW EXECUTE FUNCTION fn_roster_audit_immutable();
        """))

    safe_create_table(
        "roster_notification_outbox",
        [
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("company_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("event_type", sa.String(length=64), nullable=False),
            sa.Column("dedupe_key", sa.String(length=255), nullable=False),
            sa.Column("recipient_user_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("payload_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False, server_default=sa.text("'PENDING'")),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("correlation_id", sa.String(length=128), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id", name="pk_roster_notification_outbox"),
            sa.CheckConstraint("status IN ('PENDING', 'SENT', 'FAILED', 'SKIPPED')", name="ck_roster_notification_outbox_status_valid"),
            sa.UniqueConstraint("company_id", "dedupe_key", name="uq_roster_outbox_company_dedupe"),
            sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_roster_outbox_comp", ondelete="CASCADE"),
        ],
    )
    safe_create_index("ix_roster_outbox_due", "roster_notification_outbox", ["status", "next_retry_at"])
    safe_create_index("ix_roster_outbox_company", "roster_notification_outbox", ["company_id", "created_at"])

    # 4. Enhance `shifts`, `shift_versions`, `employee_shift_assignments`, `shift_change_requests`
    safe_add_column("shifts", sa.Column("night_premium_fixed_paise", sa.BigInteger(), nullable=True))
    safe_add_column("shifts", sa.Column("split_shift_allowed", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    safe_add_column("shifts", sa.Column("department", sa.String(length=100), nullable=True))
    safe_add_column("shifts", sa.Column("department_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shifts", sa.Column("branch_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_create_foreign_key("fk_shifts_department_id_departments", "shifts", "departments", ["department_id"], ["id"], ondelete="SET NULL")
    safe_create_foreign_key("fk_shifts_branch_id_branches", "shifts", "branches", ["branch_id"], ["id"], ondelete="SET NULL")
    _safe_create_check("shifts", "ck_shifts_night_premium_fixed_nonneg", "night_premium_fixed_paise IS NULL OR night_premium_fixed_paise >= 0")

    safe_drop_index("uq_shifts_one_active_default", "shifts")
    safe_create_index(
        "uq_shifts_one_active_default",
        "shifts",
        ["company_id"],
        unique=True,
        postgresql_where="is_default = true AND is_active = true AND deleted_at IS NULL AND department_id IS NULL AND branch_id IS NULL AND department IS NULL",
    )
    safe_create_index(
        "uq_shifts_dept_default",
        "shifts",
        ["company_id", "department_id"],
        unique=True,
        postgresql_where="is_default = true AND is_active = true AND deleted_at IS NULL AND department_id IS NOT NULL AND branch_id IS NULL",
    )
    safe_create_index(
        "uq_shifts_branch_default",
        "shifts",
        ["company_id", "branch_id"],
        unique=True,
        postgresql_where="is_default = true AND is_active = true AND deleted_at IS NULL AND branch_id IS NOT NULL AND department_id IS NULL",
    )

    safe_add_column("shift_versions", sa.Column("night_premium_fixed_paise", sa.BigInteger(), nullable=True))
    safe_add_column("shift_versions", sa.Column("split_shift_allowed", sa.Boolean(), nullable=False, server_default=sa.text("false")))

    safe_add_column("employee_shift_assignments", sa.Column("shift_version_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("employee_shift_assignments", sa.Column("is_temporary", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    safe_add_column("employee_shift_assignments", sa.Column("prior_assignment_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("employee_shift_assignments", sa.Column("reason", sa.Text(), nullable=True))
    safe_add_column("employee_shift_assignments", sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_create_foreign_key("fk_emp_assign_shift_version", "employee_shift_assignments", "shift_versions", ["shift_version_id"], ["id"], ondelete="SET NULL")
    safe_create_foreign_key("fk_emp_assign_prior_assign", "employee_shift_assignments", "employee_shift_assignments", ["prior_assignment_id"], ["id"], ondelete="SET NULL")
    safe_create_foreign_key("fk_emp_assign_created_by", "employee_shift_assignments", "users", ["created_by"], ["id"], ondelete="SET NULL")

    safe_drop_index("uq_emp_shift_assign_one_open", "employee_shift_assignments")
    safe_create_index(
        "uq_emp_shift_assign_one_open",
        "employee_shift_assignments",
        ["company_id", "employee_id"],
        unique=True,
        postgresql_where="effective_to IS NULL AND is_temporary = false",
    )
    safe_create_index(
        "ix_emp_shift_assign_temp",
        "employee_shift_assignments",
        ["company_id", "employee_id", "is_temporary", "effective_from", "effective_to"],
    )

    safe_add_column("shift_change_requests", sa.Column("cancelled_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_change_requests", sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("shift_change_requests", sa.Column("cancellation_reason", sa.Text(), nullable=True))
    safe_add_column("shift_change_requests", sa.Column("request_id", sa.String(length=128), nullable=True))
    safe_add_column("shift_change_requests", sa.Column("correlation_id", sa.String(length=128), nullable=True))
    safe_add_column("shift_change_requests", sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")))
    safe_create_foreign_key("fk_shift_change_cancelled_by", "shift_change_requests", "users", ["cancelled_by"], ["id"], ondelete="SET NULL")
    safe_create_index(
        "uq_shift_change_pending_emp_date",
        "shift_change_requests",
        ["company_id", "employee_id", "effective_date"],
        unique=True,
        postgresql_where="status = 'PENDING'",
    )

    # 5. Enhance `shift_plans`, `shift_plan_entries`, `shift_plan_revisions`
    safe_add_column("shift_plans", sa.Column("department_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("branch_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("submitted_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("approved_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("rejected_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("rejection_reason", sa.Text(), nullable=True))
    safe_add_column("shift_plans", sa.Column("locked_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("lock_reason", sa.Text(), nullable=True))
    safe_add_column("shift_plans", sa.Column("unlocked_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("unlocked_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("shift_plans", sa.Column("unlock_reason", sa.Text(), nullable=True))
    safe_add_column("shift_plans", sa.Column("published_snapshot_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    safe_add_column("shift_plans", sa.Column("current_revision", sa.Integer(), nullable=False, server_default=sa.text("1")))
    safe_add_column("shift_plans", sa.Column("template_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_create_foreign_key("fk_shift_plans_dept_id", "shift_plans", "departments", ["department_id"], ["id"], ondelete="SET NULL")
    safe_create_foreign_key("fk_shift_plans_branch_id", "shift_plans", "branches", ["branch_id"], ["id"], ondelete="SET NULL")
    safe_create_foreign_key("fk_shift_plans_template_id", "shift_plans", "roster_templates", ["template_id"], ["id"], ondelete="SET NULL")
    for col in ("submitted_by", "approved_by", "rejected_by", "locked_by", "unlocked_by"):
        safe_create_foreign_key(f"fk_shift_plans_{col}_users", "shift_plans", "users", [col], ["id"], ondelete="SET NULL")

    safe_add_column("shift_plan_entries", sa.Column("split_index", sa.Integer(), nullable=False, server_default=sa.text("1")))
    safe_add_column("shift_plan_entries", sa.Column("shift_version_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("shift_code", sa.String(length=20), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("shift_name", sa.String(length=100), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("is_overnight", sa.Boolean(), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("scheduled_gross_minutes", sa.Integer(), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("scheduled_net_minutes", sa.Integer(), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("night_premium_percent", sa.Numeric(precision=5, scale=2), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("effective_start_utc", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("effective_end_utc", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("is_weekly_off", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    safe_add_column("shift_plan_entries", sa.Column("is_holiday", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    safe_add_column("shift_plan_entries", sa.Column("weekly_off_override", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    safe_add_column("shift_plan_entries", sa.Column("source", sa.String(length=30), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("rotation_pattern_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("template_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("swap_request_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("cancelled_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plan_entries", sa.Column("cancellation_reason", sa.Text(), nullable=True))

    safe_create_foreign_key("fk_spe_shift_version", "shift_plan_entries", "shift_versions", ["shift_version_id"], ["id"], ondelete="SET NULL")
    safe_create_foreign_key("fk_spe_rotation_pattern", "shift_plan_entries", "shift_rotation_patterns", ["rotation_pattern_id"], ["id"], ondelete="SET NULL")
    safe_create_foreign_key("fk_spe_template", "shift_plan_entries", "roster_templates", ["template_id"], ["id"], ondelete="SET NULL")
    safe_create_foreign_key("fk_spe_cancelled_by", "shift_plan_entries", "users", ["cancelled_by"], ["id"], ondelete="SET NULL")
    _safe_create_check("shift_plan_entries", "ck_shift_plan_entries_split_index_pos", "split_index >= 1")

    safe_drop_constraint("uq_shift_plan_entry_plan_emp_date", "shift_plan_entries", "unique")
    safe_create_unique_constraint("uq_shift_plan_entry_plan_emp_date", "shift_plan_entries", ["plan_id", "employee_id", "shift_date", "split_index"])
    safe_drop_index("uq_shift_plan_entry_authoritative", "shift_plan_entries")
    safe_create_index(
        "uq_shift_plan_entry_authoritative",
        "shift_plan_entries",
        ["company_id", "employee_id", "shift_date", "split_index"],
        unique=True,
        postgresql_where="is_published_active = true AND cancelled_at IS NULL",
    )
    safe_create_index(
        "ix_shift_plan_entries_comp_emp_date_act",
        "shift_plan_entries",
        ["company_id", "employee_id", "shift_date", "is_published_active"],
    )

    safe_add_column("shift_plan_revisions", sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plan_revisions", sa.Column("affected_employee_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    safe_add_column("shift_plan_revisions", sa.Column("approval_by", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("shift_plan_revisions", sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("shift_plan_revisions", sa.Column("correlation_id", sa.String(length=128), nullable=True))
    safe_add_column("shift_plan_revisions", sa.Column("request_id", sa.String(length=128), nullable=True))
    safe_create_foreign_key("fk_spr_employee_id", "shift_plan_revisions", "employees", ["employee_id"], ["id"], ondelete="SET NULL")
    safe_create_foreign_key("fk_spr_approval_by", "shift_plan_revisions", "users", ["approval_by"], ["id"], ondelete="SET NULL")

    # 6. Attendance historical snapshot & computed vs approved overtime columns (R03/R08/R12/R21)
    safe_add_column("attendances", sa.Column("shift_version_id", postgresql.UUID(as_uuid=True), nullable=True))
    safe_add_column("attendances", sa.Column("night_premium_percent", sa.Numeric(precision=5, scale=2), nullable=True))
    safe_add_column("attendances", sa.Column("computed_overtime_hours", sa.Numeric(precision=6, scale=2), nullable=True))
    safe_add_column("attendances", sa.Column("approved_overtime_hours", sa.Numeric(precision=6, scale=2), nullable=True))
    safe_create_foreign_key("fk_attendances_shift_version", "attendances", "shift_versions", ["shift_version_id"], ["id"], ondelete="SET NULL")

    # 7. PostgreSQL GiST exclusion constraints preventing concurrent overlapping shift intervals & date ranges
    if _ensure_btree_gist(bind):
        if not constraint_exists("employee_shift_assignments", "excl_emp_shift_perm_no_overlap", bind=bind):
            op.execute(sa.text("""
                ALTER TABLE employee_shift_assignments
                ADD CONSTRAINT excl_emp_shift_perm_no_overlap
                EXCLUDE USING gist (
                    company_id WITH =,
                    employee_id WITH =,
                    daterange(effective_from, COALESCE(effective_to, DATE '9999-12-31'), '[]') WITH &&
                )
                WHERE (is_temporary = false)
            """))
        if not constraint_exists("employee_shift_assignments", "excl_emp_shift_temp_no_overlap", bind=bind):
            op.execute(sa.text("""
                ALTER TABLE employee_shift_assignments
                ADD CONSTRAINT excl_emp_shift_temp_no_overlap
                EXCLUDE USING gist (
                    company_id WITH =,
                    employee_id WITH =,
                    daterange(effective_from, COALESCE(effective_to, DATE '9999-12-31'), '[]') WITH &&
                )
                WHERE (is_temporary = true)
            """))
        if not constraint_exists("employee_weekly_off_schedules", "excl_emp_weekly_off_no_overlap", bind=bind):
            op.execute(sa.text("""
                ALTER TABLE employee_weekly_off_schedules
                ADD CONSTRAINT excl_emp_weekly_off_no_overlap
                EXCLUDE USING gist (
                    company_id WITH =,
                    employee_id WITH =,
                    daterange(effective_from, COALESCE(effective_to, DATE '9999-12-31'), '[]') WITH &&
                )
                WHERE (is_active = true)
            """))
        if not constraint_exists("shift_plan_entries", "excl_published_shift_interval_no_overlap", bind=bind):
            op.execute(sa.text("""
                ALTER TABLE shift_plan_entries
                ADD CONSTRAINT excl_published_shift_interval_no_overlap
                EXCLUDE USING gist (
                    company_id WITH =,
                    employee_id WITH =,
                    tstzrange(effective_start_utc, effective_end_utc, '[)') WITH &&
                )
                WHERE (is_published_active = true AND cancelled_at IS NULL AND effective_start_utc IS NOT NULL AND effective_end_utc IS NOT NULL)
            """))


def downgrade() -> None:
    bind = op.get_bind()

    for tbl, cname in (
        ("shift_plan_entries", "excl_published_shift_interval_no_overlap"),
        ("employee_weekly_off_schedules", "excl_emp_weekly_off_no_overlap"),
        ("employee_shift_assignments", "excl_emp_shift_temp_no_overlap"),
        ("employee_shift_assignments", "excl_emp_shift_perm_no_overlap"),
    ):
        safe_drop_constraint(cname, tbl, "exclude")

    safe_drop_constraint("fk_attendances_shift_version", "attendances", "foreignkey")
    for col in ("approved_overtime_hours", "computed_overtime_hours", "night_premium_percent", "shift_version_id"):
        safe_drop_column("attendances", col)

    for cname in ("fk_spr_approval_by", "fk_spr_employee_id"):
        safe_drop_constraint(cname, "shift_plan_revisions", "foreignkey")
    for col in ("request_id", "correlation_id", "approved_at", "approval_by", "affected_employee_ids", "employee_id"):
        safe_drop_column("shift_plan_revisions", col)

    safe_drop_index("ix_shift_plan_entries_comp_emp_date_act", "shift_plan_entries")
    safe_drop_index("uq_shift_plan_entry_authoritative", "shift_plan_entries")
    safe_create_index("uq_shift_plan_entry_authoritative", "shift_plan_entries", ["company_id", "employee_id", "shift_date"], unique=True, postgresql_where="is_published_active = true")
    safe_drop_constraint("uq_shift_plan_entry_plan_emp_date", "shift_plan_entries", "unique")
    safe_create_unique_constraint("uq_shift_plan_entry_plan_emp_date", "shift_plan_entries", ["plan_id", "employee_id", "shift_date"])
    safe_drop_constraint("ck_shift_plan_entries_split_index_pos", "shift_plan_entries", "check")
    for cname in ("fk_spe_cancelled_by", "fk_spe_template", "fk_spe_rotation_pattern", "fk_spe_shift_version"):
        safe_drop_constraint(cname, "shift_plan_entries", "foreignkey")
    for col in (
        "cancellation_reason", "cancelled_by", "cancelled_at", "swap_request_id", "template_id",
        "rotation_pattern_id", "source", "weekly_off_override", "is_holiday", "is_weekly_off",
        "effective_end_utc", "effective_start_utc", "night_premium_percent", "scheduled_net_minutes",
        "scheduled_gross_minutes", "is_overnight", "shift_name", "shift_code", "shift_version_id", "split_index",
    ):
        safe_drop_column("shift_plan_entries", col)

    for col in ("submitted_by", "approved_by", "rejected_by", "locked_by", "unlocked_by"):
        safe_drop_constraint(f"fk_shift_plans_{col}_users", "shift_plans", "foreignkey")
    for cname in ("fk_shift_plans_template_id", "fk_shift_plans_branch_id", "fk_shift_plans_dept_id"):
        safe_drop_constraint(cname, "shift_plans", "foreignkey")
    for col in (
        "template_id", "current_revision", "published_snapshot_json", "unlock_reason", "unlocked_at",
        "unlocked_by", "lock_reason", "locked_at", "locked_by", "rejection_reason", "rejected_at",
        "rejected_by", "approved_at", "approved_by", "submitted_at", "submitted_by", "branch_id", "department_id",
    ):
        safe_drop_column("shift_plans", col)

    safe_drop_index("uq_shift_change_pending_emp_date", "shift_change_requests")
    safe_drop_constraint("fk_shift_change_cancelled_by", "shift_change_requests", "foreignkey")
    for col in ("version", "correlation_id", "request_id", "cancellation_reason", "cancelled_at", "cancelled_by"):
        safe_drop_column("shift_change_requests", col)

    safe_drop_index("ix_emp_shift_assign_temp", "employee_shift_assignments")
    safe_drop_index("uq_emp_shift_assign_one_open", "employee_shift_assignments")
    safe_create_index("uq_emp_shift_assign_one_open", "employee_shift_assignments", ["company_id", "employee_id"], unique=True, postgresql_where="effective_to IS NULL")
    for cname in ("fk_emp_assign_created_by", "fk_emp_assign_prior_assign", "fk_emp_assign_shift_version"):
        safe_drop_constraint(cname, "employee_shift_assignments", "foreignkey")
    for col in ("created_by", "reason", "prior_assignment_id", "is_temporary", "shift_version_id"):
        safe_drop_column("employee_shift_assignments", col)

    for col in ("split_shift_allowed", "night_premium_fixed_paise"):
        safe_drop_column("shift_versions", col)

    for idx in ("uq_shifts_branch_default", "uq_shifts_dept_default", "uq_shifts_one_active_default"):
        safe_drop_index(idx, "shifts")
    safe_create_index("uq_shifts_one_active_default", "shifts", ["company_id"], unique=True, postgresql_where="is_default = true AND is_active = true AND deleted_at IS NULL")
    safe_drop_constraint("ck_shifts_night_premium_fixed_nonneg", "shifts", "check")
    safe_drop_constraint("fk_shifts_branch_id_branches", "shifts", "foreignkey")
    safe_drop_constraint("fk_shifts_department_id_departments", "shifts", "foreignkey")
    for col in ("branch_id", "department_id", "department", "split_shift_allowed", "night_premium_fixed_paise"):
        safe_drop_column("shifts", col)

    if bind.dialect.name == "postgresql":
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_roster_audit_logs_immutable ON roster_audit_logs"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_roster_audit_immutable()"))

    for tbl in (
        "roster_notification_outbox",
        "roster_audit_logs",
        "shift_swap_requests",
        "roster_template_versions",
        "roster_templates",
        "shift_rotation_assignments",
        "shift_rotation_patterns",
        "roster_staffing_rules",
        "employee_weekly_off_schedules",
        "roster_policies",
    ):
        safe_drop_table(tbl)

    safe_drop_column("employees", "timezone")
