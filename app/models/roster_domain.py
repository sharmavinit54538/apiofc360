"""Enterprise Roster domain models: policy rules, weekly offs, staffing, swaps, rotations, templates, audit & outbox."""

from __future__ import annotations

import uuid
from datetime import date, datetime, time
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    Time,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.company import Branch, Company
    from app.models.department import Department
    from app.models.employee import Employee
    from app.models.shift import Shift
    from app.models.shift_plan import ShiftPlanEntry
    from app.models.user import User


DEFAULT_SHIFT_PRECEDENCE: list[str] = [
    "PUBLISHED_ROSTER",
    "TEMPORARY_ASSIGNMENT",
    "EMPLOYEE_SHIFT",
    "DEPARTMENT_DEFAULT",
    "LOCATION_DEFAULT",
    "ORGANIZATION_DEFAULT",
]


class RosterPolicy(Base):
    """Configurable tenant/branch/department roster governance, compliance, OT & premium policy."""

    __tablename__ = "roster_policies"
    __table_args__ = (
        CheckConstraint(
            "weekly_off_mode IN ('FIXED', 'ROTATING', 'EMPLOYEE_SPECIFIC')",
            name="weekly_off_mode",
        ),
        CheckConstraint(
            "leave_conflict_mode IN ('BLOCK', 'AUTO_REPLACE', 'FLAG_FOR_REVIEW')",
            name="leave_conflict_mode",
        ),
        CheckConstraint(
            "post_publish_leave_action IN ('MARK_ON_LEAVE', 'REVOKE_ROSTER_ENTRY', 'FLAG_CONFLICT')",
            name="post_publish_leave_action",
        ),
        CheckConstraint(
            "holiday_work_policy IN ('BLOCK', 'COMP_OFF', 'OVERTIME', 'ALLOW_WITH_PREMIUM')",
            name="holiday_work_policy",
        ),
        CheckConstraint(
            "min_split_gap_minutes >= 0 AND min_split_gap_minutes <= 720",
            name="split_gap_bounds",
        ),
        CheckConstraint(
            "min_rest_hours_between_shifts IS NULL OR min_rest_hours_between_shifts >= 0",
            name="min_rest_nonneg",
        ),
        CheckConstraint(
            "max_daily_hours IS NULL OR max_daily_hours > 0",
            name="max_daily_pos",
        ),
        CheckConstraint(
            "max_weekly_hours IS NULL OR max_weekly_hours > 0",
            name="max_weekly_pos",
        ),
        CheckConstraint(
            "max_consecutive_working_days IS NULL OR max_consecutive_working_days >= 1",
            name="max_consec_pos",
        ),
        Index(
            "uq_roster_policy_org_active",
            "company_id",
            unique=True,
            postgresql_where=text("branch_id IS NULL AND department_id IS NULL AND is_active = true"),
            sqlite_where=text("branch_id IS NULL AND department_id IS NULL AND is_active = 1"),
        ),
        Index(
            "uq_roster_policy_branch_active",
            "company_id",
            "branch_id",
            unique=True,
            postgresql_where=text("branch_id IS NOT NULL AND department_id IS NULL AND is_active = true"),
            sqlite_where=text("branch_id IS NOT NULL AND department_id IS NULL AND is_active = 1"),
        ),
        Index(
            "uq_roster_policy_dept_active",
            "company_id",
            "department_id",
            unique=True,
            postgresql_where=text("department_id IS NOT NULL AND branch_id IS NULL AND is_active = true"),
            sqlite_where=text("department_id IS NOT NULL AND branch_id IS NULL AND is_active = 1"),
        ),
        Index(
            "uq_roster_policy_branch_dept_active",
            "company_id",
            "branch_id",
            "department_id",
            unique=True,
            postgresql_where=text("branch_id IS NOT NULL AND department_id IS NOT NULL AND is_active = true"),
            sqlite_where=text("branch_id IS NOT NULL AND department_id IS NOT NULL AND is_active = 1"),
        ),
        Index("ix_roster_policies_company_active", "company_id", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    branch_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("branches.id", ondelete="CASCADE"), nullable=True
    )
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("departments.id", ondelete="CASCADE"), nullable=True
    )
    policy_name: Mapped[str] = mapped_column(
        String(120), nullable=False, default="Default Roster Policy", server_default=text("'Default Roster Policy'")
    )

    shift_resolution_precedence: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=lambda: list(DEFAULT_SHIFT_PRECEDENCE),
    )
    default_weekly_off_days: Mapped[list[int]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=lambda: [5, 6],
    )
    weekly_off_mode: Mapped[str] = mapped_column(
        String(30), nullable=False, default="FIXED", server_default=text("'FIXED'")
    )
    allow_split_shifts: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    min_split_gap_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=60, server_default=text("60")
    )
    leave_conflict_mode: Mapped[str] = mapped_column(
        String(30), nullable=False, default="BLOCK", server_default=text("'BLOCK'")
    )
    post_publish_leave_action: Mapped[str] = mapped_column(
        String(30), nullable=False, default="MARK_ON_LEAVE", server_default=text("'MARK_ON_LEAVE'")
    )
    holiday_work_policy: Mapped[str] = mapped_column(
        String(30), nullable=False, default="COMP_OFF", server_default=text("'COMP_OFF'")
    )
    allow_shift_swaps: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    swap_requires_peer_consent: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    swap_requires_manager_approval: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    min_rest_hours_between_shifts: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    max_daily_hours: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    max_weekly_hours: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    max_consecutive_working_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    allow_compliance_exception_override: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    enforce_min_staffing_on_publish: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    eligible_employment_types: Mapped[list[str] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    ot_calculation_mode: Mapped[str] = mapped_column(
        String(30), nullable=False, default="NET_HOURS", server_default=text("'NET_HOURS'")
    )
    require_ot_approval_for_payroll: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    weekend_ot_multiplier: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    holiday_ot_multiplier: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    night_premium_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    night_window_start: Mapped[time | None] = mapped_column(Time, nullable=True)
    night_window_end: Mapped[time | None] = mapped_column(Time, nullable=True)
    night_premium_calculation: Mapped[str] = mapped_column(
        String(30), nullable=False, default="PERCENT_OF_BASIC", server_default=text("'PERCENT_OF_BASIC'")
    )
    night_premium_rounding: Mapped[str] = mapped_column(
        String(20), nullable=False, default="HALF_UP", server_default=text("'HALF_UP'")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class EmployeeWeeklyOffSchedule(Base):
    """Per-employee effective-dated fixed, alternating, or rotating weekly off schedule."""

    __tablename__ = "employee_weekly_off_schedules"
    __table_args__ = (
        CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="dates"),
        CheckConstraint(
            "pattern_type IN ('FIXED', 'ALTERNATING_WEEKS', 'ROTATING_CYCLE')",
            name="pattern_type",
        ),
        CheckConstraint("cycle_weeks >= 1", name="cycle_weeks_pos"),
        Index("ix_emp_weekly_off_comp_emp_eff", "company_id", "employee_id", "effective_from"),
        Index(
            "uq_emp_weekly_off_open",
            "company_id",
            "employee_id",
            unique=True,
            postgresql_where=text("effective_to IS NULL AND is_active = true"),
            sqlite_where=text("effective_to IS NULL AND is_active = 1"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    pattern_type: Mapped[str] = mapped_column(
        String(30), nullable=False, default="FIXED", server_default=text("'FIXED'")
    )
    weekly_off_days: Mapped[list[int]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    cycle_weeks: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    rotation_config: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class RosterStaffingRule(Base):
    """Configurable min/max headcount staffing targets per department/branch/role/shift."""

    __tablename__ = "roster_staffing_rules"
    __table_args__ = (
        CheckConstraint("min_staff >= 0", name="min_nonneg"),
        CheckConstraint("max_staff IS NULL OR max_staff >= min_staff", name="max_ge_min"),
        CheckConstraint("day_of_week IS NULL OR (day_of_week >= 0 AND day_of_week <= 6)", name="dow_bounds"),
        Index("ix_roster_staffing_company_active", "company_id", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    department: Mapped[str | None] = mapped_column(String(100), nullable=True)
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("departments.id", ondelete="CASCADE"), nullable=True
    )
    branch_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("branches.id", ondelete="CASCADE"), nullable=True
    )
    designation: Mapped[str | None] = mapped_column(String(100), nullable=True)
    shift_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("shifts.id", ondelete="CASCADE"), nullable=True
    )
    day_of_week: Mapped[int | None] = mapped_column(Integer, nullable=True)
    min_staff: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    max_staff: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_staff: Mapped[int | None] = mapped_column(Integer, nullable=True)
    block_on_breach: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ShiftSwapRequest(Base):
    """Employee shift swap request with peer consent, compliance check, and atomic swap."""

    __tablename__ = "shift_swap_requests"
    __table_args__ = (
        CheckConstraint("requester_employee_id <> target_employee_id", name="diff_employees"),
        CheckConstraint("requester_entry_id <> target_entry_id", name="diff_entries"),
        CheckConstraint(
            "peer_consent_status IN ('PENDING', 'ACCEPTED', 'DECLINED', 'NOT_REQUIRED')",
            name="peer_consent_status",
        ),
        CheckConstraint(
            "status IN ('PENDING_PEER', 'PENDING_APPROVAL', 'APPROVED', 'REJECTED', 'CANCELLED', 'WITHDRAWN')",
            name="status_valid",
        ),
        Index("ix_shift_swap_company_status", "company_id", "status"),
        Index("ix_shift_swap_req_emp", "company_id", "requester_employee_id"),
        Index("ix_shift_swap_tgt_emp", "company_id", "target_employee_id"),
        Index(
            "uq_shift_swap_active_entries",
            "company_id",
            "requester_entry_id",
            "target_entry_id",
            unique=True,
            postgresql_where=text("status IN ('PENDING_PEER', 'PENDING_APPROVAL')"),
            sqlite_where=text("status IN ('PENDING_PEER', 'PENDING_APPROVAL')"),
        ),
        Index(
            "uq_shift_swap_idempotency",
            "company_id",
            "requester_employee_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    requester_employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    target_employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    requester_entry_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("shift_plan_entries.id", ondelete="RESTRICT"), nullable=False
    )
    target_entry_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("shift_plan_entries.id", ondelete="RESTRICT"), nullable=False
    )
    requester_shift_date: Mapped[date] = mapped_column(Date, nullable=False)
    target_shift_date: Mapped[date] = mapped_column(Date, nullable=False)
    requester_shift_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("shifts.id", ondelete="SET NULL"), nullable=True
    )
    target_shift_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("shifts.id", ondelete="SET NULL"), nullable=True
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    peer_consent_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )
    peer_responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(
        String(25), nullable=False, default="PENDING_PEER", server_default=text("'PENDING_PEER'")
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ShiftRotationPattern(Base):
    """Configurable automatic shift rotation cycle (daily, weekly, custom)."""

    __tablename__ = "shift_rotation_patterns"
    __table_args__ = (
        CheckConstraint("rotation_type IN ('DAILY', 'WEEKLY', 'CUSTOM')", name="rotation_type"),
        CheckConstraint("cycle_length_days >= 1", name="cycle_length_pos"),
        UniqueConstraint("company_id", "code", name="uq_shift_rot_pattern_company_code"),
        Index("ix_shift_rot_patterns_company_active", "company_id", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    code: Mapped[str] = mapped_column(String(40), nullable=False)
    rotation_type: Mapped[str] = mapped_column(String(20), nullable=False, default="WEEKLY", server_default=text("'WEEKLY'"))
    cycle_length_days: Mapped[int] = mapped_column(Integer, nullable=False)
    sequence_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ShiftRotationAssignment(Base):
    """Assignment of an employee to a shift rotation pattern with deterministic anchor date."""

    __tablename__ = "shift_rotation_assignments"
    __table_args__ = (
        CheckConstraint("end_date IS NULL OR end_date >= start_date", name="dates"),
        CheckConstraint("offset_days >= 0", name="offset_nonneg"),
        Index("ix_shift_rot_assign_comp_emp", "company_id", "employee_id", "start_date"),
        Index(
            "uq_shift_rot_assign_open",
            "company_id",
            "employee_id",
            unique=True,
            postgresql_where=text("end_date IS NULL AND is_active = true"),
            sqlite_where=text("end_date IS NULL AND is_active = 1"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    pattern_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("shift_rotation_patterns.id", ondelete="CASCADE"), nullable=False
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    offset_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class RosterTemplate(Base):
    """Reusable recurring roster template with versioning and effective date range."""

    __tablename__ = "roster_templates"
    __table_args__ = (
        CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="dates"),
        CheckConstraint("recurrence_type IN ('WEEKLY', 'BIWEEKLY', 'MONTHLY', 'CUSTOM')", name="recurrence_type"),
        UniqueConstraint("company_id", "code", name="uq_roster_template_company_code"),
        Index("ix_roster_templates_company_active", "company_id", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    code: Mapped[str] = mapped_column(String(40), nullable=False)
    department: Mapped[str | None] = mapped_column(String(100), nullable=True)
    branch_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("branches.id", ondelete="SET NULL"), nullable=True
    )
    recurrence_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default="WEEKLY", server_default=text("'WEEKLY'")
    )
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class RosterTemplateVersion(Base):
    """Immutable versioned pattern snapshot for a RosterTemplate."""

    __tablename__ = "roster_template_versions"
    __table_args__ = (
        CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="dates"),
        UniqueConstraint("template_id", "version_number", name="uq_roster_template_ver_num"),
        Index("ix_roster_template_ver_comp_tpl", "company_id", "template_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    template_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("roster_templates.id", ondelete="CASCADE"), nullable=False
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    pattern_json: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False
    )
    recurrence_rule: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    exceptions_json: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    respect_holidays: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    respect_weekly_offs: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    change_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class RosterAuditLog(Base):
    """Immutable append-only audit trail for every significant roster/shift/compliance event."""

    __tablename__ = "roster_audit_logs"
    __table_args__ = (
        Index("ix_roster_audit_company_created", "company_id", "created_at"),
        Index("ix_roster_audit_entity", "company_id", "entity_type", "entity_id"),
        Index("ix_roster_audit_employee", "company_id", "employee_id", "created_at"),
        Index("ix_roster_audit_correlation", "correlation_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    employee_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="SET NULL"), nullable=True
    )
    entity_type: Mapped[str] = mapped_column(String(60), nullable=False)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    previous_values: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    new_values: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    exception_type: Mapped[str | None] = mapped_column(String(60), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


@event.listens_for(RosterAuditLog, "before_update")
@event.listens_for(RosterAuditLog, "before_delete")
def _protect_roster_audit_immutability(mapper, connection, target) -> None:
    """Block ORM-level tampering with immutable roster audit logs."""
    raise ValueError("RosterAuditLog rows are append-only and immutable.")


class RosterNotificationOutbox(Base):
    """Transactional outbox guaranteeing reliable, deduplicated, tenant-isolated roster notifications."""

    __tablename__ = "roster_notification_outbox"
    __table_args__ = (
        CheckConstraint("status IN ('PENDING', 'SENT', 'FAILED', 'SKIPPED')", name="status_valid"),
        UniqueConstraint("company_id", "dedupe_key", name="uq_roster_outbox_company_dedupe"),
        Index("ix_roster_outbox_due", "status", "next_retry_at"),
        Index("ix_roster_outbox_company", "company_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    recipient_user_ids: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    next_retry_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
