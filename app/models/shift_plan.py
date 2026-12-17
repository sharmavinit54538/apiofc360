"""AI Shift Planner models."""
from __future__ import annotations
from datetime import date, datetime, time
from decimal import Decimal
from typing import TYPE_CHECKING
import uuid
from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum as SQLEnum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.db.base import Base
if TYPE_CHECKING:
    from app.models.company import Company
    from app.models.employee import Employee

import enum


class ShiftPlanStatus(str, enum.Enum):
    DRAFT = "DRAFT"
    SUBMITTED = "SUBMITTED"
    APPROVED = "APPROVED"
    PUBLISHED = "PUBLISHED"
    LOCKED = "LOCKED"
    REVISED = "REVISED"
    ARCHIVED = "ARCHIVED"


class ShiftPlanSource(str, enum.Enum):
    AI = "AI"
    MANUAL = "MANUAL"


class ShiftType(str, enum.Enum):
    DAY = "DAY"
    NIGHT = "NIGHT"
    MORNING = "MORNING"
    EVENING = "EVENING"
    OVERTIME = "OVERTIME"
    ROTATION = "ROTATION"
    HOLIDAY = "HOLIDAY"
    OFF = "OFF"
    WEEKLY_OFF = "WEEKLY_OFF"
    LEAVE = "LEAVE"
    TRAINING = "TRAINING"
    WFH = "WFH"


class EntryApprovalStatus(str, enum.Enum):
    APPROVED = "APPROVED"
    PENDING = "PENDING"
    REJECTED = "REJECTED"


class ShiftPlan(Base):
    __tablename__ = "shift_plans"
    __table_args__ = (
        Index("ix_shift_plans_company_id", "company_id"),
        Index("ix_shift_plans_status", "status"),
        CheckConstraint("period_end >= period_start", name="ck_shift_plans_period"),
    )
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    department: Mapped[str | None] = mapped_column(String(100), nullable=True)
    department_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("departments.id", ondelete="SET NULL"), nullable=True)
    branch_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("branches.id", ondelete="SET NULL"), nullable=True)
    plan_type: Mapped[str] = mapped_column(String(30), nullable=False)  # WEEKLY, MONTHLY, ROTATION, HOLIDAY
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[ShiftPlanStatus] = mapped_column(
        SQLEnum(ShiftPlanStatus, name="shift_plan_status", create_type=False),
        nullable=False,
        default=ShiftPlanStatus.DRAFT,
    )
    source: Mapped[ShiftPlanSource] = mapped_column(
        SQLEnum(ShiftPlanSource, name="shift_plan_source", create_type=False),
        nullable=False,
        default=ShiftPlanSource.MANUAL,
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejected_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    locked_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lock_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    unlocked_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    unlocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    unlock_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_optimization_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    validation_report: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    published_snapshot_json: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB, "postgresql"), nullable=True)
    current_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    template_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("roster_templates.id", ondelete="SET NULL"), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    allow_split_shifts: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    archived_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    company: Mapped[Company] = relationship("Company", lazy="select")
    entries: Mapped[list[ShiftPlanEntry]] = relationship("ShiftPlanEntry", back_populates="plan", cascade="all, delete-orphan", lazy="select")

class ShiftPlanEntry(Base):
    __tablename__ = "shift_plan_entries"
    __table_args__ = (
        CheckConstraint(
            "break_duration_minutes IS NULL OR (break_duration_minutes >= 0 AND break_duration_minutes <= 180)",
            name="break",
        ),
        CheckConstraint("split_index >= 1", name="split_index_pos"),
        Index(
            "uq_shift_plan_entry_authoritative",
            "company_id",
            "employee_id",
            "shift_date",
            "split_index",
            unique=True,
            postgresql_where=text("is_published_active = true AND cancelled_at IS NULL"),
            sqlite_where=text("is_published_active = 1 AND cancelled_at IS NULL"),
        ),
        Index("ix_shift_plan_entries_plan_id", "plan_id"),
        Index("ix_shift_plan_entries_employee_id", "employee_id"),
        Index("ix_shift_plan_entries_shift_date", "shift_date"),
        Index("ix_shift_plan_entries_company_id", "company_id"),
        Index("ix_shift_plan_entries_approval", "approval_status"),
        Index("ix_shift_plan_entries_comp_emp_date_act", "company_id", "employee_id", "shift_date", "is_published_active"),
        UniqueConstraint("plan_id", "employee_id", "shift_date", "split_index", name="uq_shift_plan_entry_plan_emp_date"),
    )
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    plan_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("shift_plans.id", ondelete="CASCADE"), nullable=False)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    employee_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False)
    shift_date: Mapped[date] = mapped_column(Date, nullable=False)
    split_index: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    shift_type: Mapped[ShiftType] = mapped_column(
        SQLEnum(ShiftType, name="shift_type", native_enum=False, length=30, create_constraint=False),
        nullable=False,
    )
    shift_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("shifts.id", ondelete="SET NULL"), nullable=True)
    shift_version_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("shift_versions.id", ondelete="SET NULL"), nullable=True)
    shift_code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    shift_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    start_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    end_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    is_overnight: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    break_duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    scheduled_gross_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    scheduled_net_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    night_premium_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    work_location: Mapped[str | None] = mapped_column(String(150), nullable=True)
    effective_start_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    effective_end_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approval_status: Mapped[EntryApprovalStatus] = mapped_column(
        SQLEnum(EntryApprovalStatus, name="entry_approval_status", create_type=False),
        nullable=False,
        default=EntryApprovalStatus.PENDING,
    )
    is_published_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    is_override: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    override_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_weekly_off: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    is_holiday: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    weekly_off_override: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    source: Mapped[str | None] = mapped_column(String(30), nullable=True)
    rotation_pattern_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("shift_rotation_patterns.id", ondelete="SET NULL"), nullable=True)
    template_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("roster_templates.id", ondelete="SET NULL"), nullable=True)
    swap_request_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    approved_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejected_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    plan: Mapped[ShiftPlan] = relationship("ShiftPlan", back_populates="entries")
    employee: Mapped[Employee] = relationship("Employee", lazy="select")


class ShiftPlanRevision(Base):
    """Immutable audit revision record for roster plans and entries."""

    __tablename__ = "shift_plan_revisions"
    __table_args__ = (
        Index("ix_shift_plan_rev_company_plan", "company_id", "plan_id"),
        Index("ix_shift_plan_rev_entry_id", "entry_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    plan_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("shift_plans.id", ondelete="CASCADE"), nullable=True)
    entry_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    employee_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="SET NULL"), nullable=True)
    affected_employee_ids: Mapped[list[str] | None] = mapped_column(JSON().with_variant(JSONB, "postgresql"), nullable=True)
    revision_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approval_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    previous_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    new_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
