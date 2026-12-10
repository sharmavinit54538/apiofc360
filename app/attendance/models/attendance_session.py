"""Database model for employee same-day attendance check-in/check-out sessions."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Optional

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.attendance.models.attendance import Attendance
    from app.models.company import Company
    from app.models.employee import Employee


class AttendanceSession(Base):
    """Tracks discrete check-in/check-out cycles within a single daily attendance record."""

    __tablename__ = "attendance_sessions"
    __table_args__ = (
        UniqueConstraint("attendance_id", "session_number", name="uq_attendance_session_number"),
        CheckConstraint(
            "check_out_time IS NULL OR check_out_time >= check_in_time",
            name="ck_attendance_session_chronology",
        ),
        Index(
            "uq_attendance_sessions_open_session",
            "attendance_id",
            unique=True,
            postgresql_where=text("check_out_time IS NULL"),
        ),
        Index("ix_attendance_sessions_attendance_id", "attendance_id"),
        Index("ix_attendance_sessions_employee_id", "employee_id"),
        Index("ix_attendance_sessions_company_id", "company_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    attendance_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("attendances.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )

    session_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    check_in_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    check_out_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_minutes: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Check-in geo / device / face verification fields
    check_in_latitude: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    check_in_longitude: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    check_in_location_accuracy: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    check_in_device_info: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    check_in_ip_address: Mapped[Optional[str]] = mapped_column(String(45), nullable=True)
    check_in_image_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    check_in_face_distance: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    check_in_liveness_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Check-out geo / device / face verification fields
    check_out_latitude: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    check_out_longitude: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    check_out_location_accuracy: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    check_out_device_info: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    check_out_ip_address: Mapped[Optional[str]] = mapped_column(String(45), nullable=True)
    check_out_image_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    check_out_face_distance: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    check_out_liveness_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    notes: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    # Relationships
    attendance: Mapped[Attendance] = relationship(
        "app.attendance.models.attendance.Attendance", back_populates="sessions", lazy="select"
    )
    employee: Mapped[Employee] = relationship("Employee", lazy="select")
    company: Mapped[Optional[Company]] = relationship("Company", lazy="select")
