"""Shift database models."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
import uuid

from sqlalchemy import (
    JSON, BigInteger, Boolean, CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, Time,
    UniqueConstraint, func, text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, synonym

from app.db.base import Base


def _default_working_days() -> list[str]:
    return ["Mon", "Tue", "Wed", "Thu", "Fri"]


class Shift(Base):
    """Shift definition with timezone-aware times and configuration."""

    __tablename__ = "shifts"
    __table_args__ = (
        # Regular indexes
        Index("ix_shifts_company_id", "company_id"),
        Index("ix_shifts_is_active", "is_active"),
        Index("ix_shifts_deleted_at", "deleted_at"),
        # Constraints
        CheckConstraint("start_time <> end_time", name="ck_shifts_start_ne_end"),
        CheckConstraint("grace_period_minutes >= 0 AND grace_period_minutes <= 120",
                        name="ck_shifts_grace_period_range"),
        CheckConstraint("break_duration_minutes >= 0 AND break_duration_minutes <= 180",
                        name="ck_shifts_break_range"),
        CheckConstraint("night_premium_percent >= 0 AND night_premium_percent <= 100",
                        name="ck_shifts_night_premium_range"),
        CheckConstraint("night_premium_fixed_paise IS NULL OR night_premium_fixed_paise >= 0",
                        name="ck_shifts_night_premium_fixed_nonneg"),
        Index(
            "uq_shifts_one_active_default",
            "company_id",
            unique=True,
            postgresql_where=text("is_default = true AND is_active = true AND deleted_at IS NULL AND department_id IS NULL AND branch_id IS NULL AND department IS NULL"),
            sqlite_where=text("is_default = 1 AND is_active = 1 AND deleted_at IS NULL AND department_id IS NULL AND branch_id IS NULL AND department IS NULL"),
        ),
        Index(
            "uq_shifts_dept_default",
            "company_id",
            "department_id",
            unique=True,
            postgresql_where=text("is_default = true AND is_active = true AND deleted_at IS NULL AND department_id IS NOT NULL AND branch_id IS NULL"),
            sqlite_where=text("is_default = 1 AND is_active = 1 AND deleted_at IS NULL AND department_id IS NOT NULL AND branch_id IS NULL"),
        ),
        Index(
            "uq_shifts_branch_default",
            "company_id",
            "branch_id",
            unique=True,
            postgresql_where=text("is_default = true AND is_active = true AND deleted_at IS NULL AND branch_id IS NOT NULL AND department_id IS NULL"),
            sqlite_where=text("is_default = 1 AND is_active = 1 AND deleted_at IS NULL AND branch_id IS NOT NULL AND department_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    code: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    is_overnight: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    duration_minutes: Mapped[int] = mapped_column(nullable=False, default=0)
    grace_period_minutes: Mapped[int] = mapped_column(nullable=False, default=15)
    break_duration_minutes: Mapped[int] = mapped_column(nullable=False, default=60)
    work_hours: Mapped[float] = mapped_column(Numeric(4, 2), nullable=False, default=0.0)
    is_night_shift: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    night_premium_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=0)
    night_premium_fixed_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    split_shift_allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    department: Mapped[str | None] = mapped_column(String(100), nullable=True)
    department_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("departments.id", ondelete="SET NULL"), nullable=True)
    branch_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("branches.id", ondelete="SET NULL"), nullable=True)
    working_days: Mapped[list[str]] = mapped_column(JSON, nullable=False,
        default=_default_working_days)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    color: Mapped[str | None] = mapped_column(String(9), nullable=True)  # #RRGGBB or #RRGGBBAA
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def assigned_employees_count(self) -> int:
        """Count of currently assigned employees (denormalized, set by service)."""
        return getattr(self, "_assigned_employees_count", 0)


class ShiftVersion(Base):
    """Effective-dated immutable snapshot of shift timings and rules."""

    __tablename__ = "shift_versions"
    __table_args__ = (
        UniqueConstraint("shift_id", "version_number", name="uq_shift_versions_shift_ver"),
        CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="dates"),
        CheckConstraint("start_time <> end_time", name="start_ne_end"),
        CheckConstraint("grace_period_minutes >= 0 AND grace_period_minutes <= 120", name="grace"),
        CheckConstraint("break_duration_minutes >= 0 AND break_duration_minutes <= 180", name="break"),
        Index("ix_shift_versions_company_shift_eff", "company_id", "shift_id", "effective_from"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    shift_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("shifts.id", ondelete="CASCADE"), nullable=False
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    code: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    is_overnight: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    grace_period_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=15)
    break_duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    work_hours: Mapped[float] = mapped_column(Numeric(4, 2), nullable=False, default=0.0)
    is_night_shift: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    night_premium_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=0)
    night_premium_fixed_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    split_shift_allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    working_days: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=_default_working_days)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    change_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class EmployeeShiftAssignment(Base):
    """Effective-dated employee shift assignment."""

    __tablename__ = "employee_shift_assignments"
    __table_args__ = (
        CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="dates"),
        Index(
            "uq_emp_shift_assign_one_open",
            "company_id",
            "employee_id",
            unique=True,
            postgresql_where=text("effective_to IS NULL AND is_temporary = false"),
            sqlite_where=text("effective_to IS NULL AND is_temporary = 0"),
        ),
        Index("ix_emp_shift_assign_employee", "employee_id"),
        Index("ix_emp_shift_assign_shift", "shift_id"),
        Index("ix_emp_shift_assign_company", "company_id"),
        Index("ix_emp_shift_assign_effective", "employee_id", "effective_from"),
        Index("ix_emp_shift_assign_temp", "company_id", "employee_id", "is_temporary", "effective_from", "effective_to"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="CASCADE"),
        nullable=False,
    )
    shift_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("shifts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    shift_version_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("shift_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_temporary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    prior_assignment_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employee_shift_assignments.id", ondelete="SET NULL"),
        nullable=True,
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    assigned_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class ShiftChangeRequest(Base):
    """Employee shift change request."""

    __tablename__ = "shift_change_requests"
    __table_args__ = (
        CheckConstraint("end_date IS NULL OR end_date >= effective_date", name="dates"),
        Index("ix_shift_change_company_status", "company_id", "status"),
        Index("ix_shift_change_employee_created", "employee_id", "created_at"),
        Index("ix_shift_change_status", "status"),
        Index(
            "uq_shift_change_pending_emp_date",
            "company_id",
            "employee_id",
            "effective_date",
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
            sqlite_where=text("status = 'PENDING'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="CASCADE"),
        nullable=False,
    )
    current_shift_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("shifts.id", ondelete="SET NULL"),
        nullable=True,
    )
    requested_shift_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("shifts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    target_roster_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("shift_plan_entries.id", ondelete="SET NULL", name="fk_shift_change_req_target_roster"),
        nullable=True,
    )
    applied_assignment_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employee_shift_assignments.id", ondelete="SET NULL", name="fk_shift_change_req_applied_assign"),
        nullable=True,
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING")
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

class ShiftAllowancePolicy(Base):
    """Company policy for a shift-specific fixed allowance.

    ``shift_id`` is optional; when present it takes precedence over the broader
    ``shift_type`` rule.  Amounts are stored in paise and the three statutory
    flags tell the payroll engine whether the allowance belongs in each base.
    """

    __tablename__ = "shift_allowance_policies"
    __table_args__ = (
        Index("ix_shift_allowance_company_type", "company_id", "shift_type"),
        Index("ix_shift_allowance_shift", "shift_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True
    )
    shift_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("shifts.id", ondelete="CASCADE"), nullable=True
    )
    # GENERAL | MORNING | EVENING | NIGHT | ROTATIONAL | WEEKEND | HOLIDAY |
    # EMERGENCY.  A string rather than a DB enum keeps policy rollout additive.
    shift_type: Mapped[str] = mapped_column(String(30), nullable=False, default="GENERAL")
    allowance_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    is_esi_applicable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_pf_applicable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_taxable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    effective_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Concise compatibility aliases for API clients.
    allowance_amount_paise = synonym("allowance_paise")
    amount_paise = synonym("allowance_paise")
    shift_code = synonym("shift_type")
    esi_applicable = synonym("is_esi_applicable")
    pf_applicable = synonym("is_pf_applicable")
    taxable = synonym("is_taxable")
