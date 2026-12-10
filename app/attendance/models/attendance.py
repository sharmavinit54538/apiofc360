"""Database model for daily Face Attendance logs."""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, Numeric, String, UniqueConstraint, func, text, CheckConstraint,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

from app.attendance.models.attendance_break import AttendanceBreak
from app.attendance.models.attendance_session import AttendanceSession

if TYPE_CHECKING:
    from app.models.employee import Employee
    from app.models.company import Company


class AttendanceState(str, enum.Enum):
    """Attendance state machine states."""
    CHECKED_IN = "CHECKED_IN"
    ON_BREAK = "ON_BREAK"
    CHECKED_OUT = "CHECKED_OUT"
    AUTO_CHECKED_OUT = "AUTO_CHECKED_OUT"
    CORRECTION_PENDING = "CORRECTION_PENDING"
    CORRECTED = "CORRECTED"


class Attendance(Base):
    """Daily face attendance log record."""

    __tablename__ = "attendances"
    __table_args__ = (
        UniqueConstraint("employee_id", "date", name="uq_employee_date_attendance"),
        CheckConstraint("check_out_time IS NULL OR check_out_time >= check_in_time", name="ck_attendance_punch_chronology"),
        # Partial unique index: prevent multiple active sessions (no check_out_time) per employee
        Index("uq_attendance_open_session", "employee_id", unique=True, 
              postgresql_where=text("check_out_time IS NULL")),
        Index("ix_attendances_employee_id", "employee_id"),
        Index("ix_attendances_company_id", "company_id"),
        Index("ix_attendances_date", "date"),
        Index("ix_attendances_state", "attendance_state"),
        Index("ix_attendances_check_out_time", "check_out_time"),
        # Check constraint for valid attendance states
        CheckConstraint(
            "attendance_state IN ('CHECKED_IN', 'ON_BREAK', 'CHECKED_OUT', 'AUTO_CHECKED_OUT', 'CORRECTION_PENDING', 'CORRECTED')",
            name="ck_attendance_state_valid"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    leave_request_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("leave_requests.id", ondelete="SET NULL"), nullable=True, index=True
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True
    )
    date: Mapped[date] = mapped_column(Date, nullable=False, default=date.today)

    check_in_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    check_out_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    face_image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    captured_face_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    checkout_image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # Approved leave uses the leave type as the attendance status (up to 50 characters).
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="Present", server_default=text("'Present'"))
    punch_type: Mapped[str] = mapped_column(String(10), nullable=False, default="IN", server_default=text("'IN'"))
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    punch_verified_by: Mapped[str | None] = mapped_column(String(20), nullable=True, default="FACE", server_default=text("'FACE'"))
    attendance_state: Mapped[AttendanceState] = mapped_column(
        String(30), nullable=False, default=AttendanceState.CHECKED_IN, server_default=text("'CHECKED_IN'")
    )
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)

    latitude: Mapped[float | None] = mapped_column(nullable=True)
    longitude: Mapped[float | None] = mapped_column(nullable=True)
    location_accuracy: Mapped[float | None] = mapped_column(nullable=True)
    device_info: Mapped[str | None] = mapped_column(String(255), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)

    working_hours: Mapped[float | None] = mapped_column(nullable=True)
    break_duration: Mapped[float | None] = mapped_column(nullable=True, default=0.0, server_default=text("0.0"))

    liveness_score: Mapped[float | None] = mapped_column(nullable=True)
    face_distance: Mapped[float | None] = mapped_column(nullable=True)

    is_late: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False, server_default=text("false"))
    late_minutes: Mapped[int | None] = mapped_column(nullable=True, default=0, server_default=text("0"))
    shift_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("shifts.id", ondelete="SET NULL"), nullable=True
    )
    shift_version_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("shift_versions.id", ondelete="SET NULL"), nullable=True
    )
    shift_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    shift_source: Mapped[str | None] = mapped_column(String(30), nullable=True)

    scheduled_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scheduled_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scheduled_break_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    scheduled_net_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    night_premium_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)

    is_early_checkout: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    early_minutes: Mapped[int] = mapped_column(nullable=False, default=0, server_default=text("0"))
    overtime_hours: Mapped[float] = mapped_column(nullable=False, default=0.0, server_default=text("0.0"))
    computed_overtime_hours: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    approved_overtime_hours: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)

    is_off_day_work: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    is_holiday_work: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))

    auto_closed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    auto_closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    # Relationships
    employee: Mapped[Employee] = relationship("Employee", lazy="select")
    company: Mapped[Company | None] = relationship("Company", lazy="select")
    breaks: Mapped[list[AttendanceBreak]] = relationship("AttendanceBreak", back_populates="attendance", cascade="all, delete-orphan", lazy="select")
    sessions: Mapped[list[AttendanceSession]] = relationship("AttendanceSession", back_populates="attendance", cascade="all, delete-orphan", order_by="AttendanceSession.session_number", lazy="select")

