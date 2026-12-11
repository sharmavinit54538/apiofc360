"""Database models for Leave Requests."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger, Boolean, Date, DateTime, ForeignKey, Index, Integer, JSON, Numeric, String, Text, UniqueConstraint, func, text
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship, synonym

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.employee import Employee
    from app.models.user import User


class LeaveRequest(Base):
    """Leave request applications submitted by employees."""

    __tablename__ = "leave_requests"
    __table_args__ = (
        UniqueConstraint("employee_id", "idempotency_key", name="uq_leave_requests_employee_idempotency"),
        Index("ix_leave_requests_employee_id", "employee_id"),
        Index("ix_leave_requests_status", "status"),
        Index("ix_leave_requests_dates", "start_date", "end_date"),
        Index("ix_leave_requests_emp_sort", "employee_id", "start_date", "created_at"),
        Index("ix_leave_requests_status_sort", "status", "start_date", "created_at"),
        Index(
            "ix_leave_requests_pending_emp_sort",
            "employee_id",
            "start_date",
            "created_at",
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index(
            "ix_leave_requests_pending_emp_type",
            "employee_id",
            "leave_type",
            postgresql_where=text("status = 'PENDING'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    employee_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False)
    
    leave_type: Mapped[str] = mapped_column(String(50), nullable=False)  # Sick Leave, Casual Leave, Vacation Leave
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    total_days: Mapped[Decimal] = mapped_column(Numeric(4, 1), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    idempotency_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="PENDING", server_default=text("'PENDING'"))  # PENDING, APPROVED, REJECTED, CANCELLED
    
    approved_by_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Review fields (new)
    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    auto_approved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    exception_reasons: Mapped[list | None] = mapped_column(JSON, nullable=True)
    policy_trace_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    approval_source: Mapped[str | None] = mapped_column(String(30), nullable=True)

    # Duration and half-day support
    duration_type: Mapped[str] = mapped_column(String(20), nullable=False, default="FULL_DAY", server_default=text("'FULL_DAY'"))  # FULL_DAY, HALF_DAY, FIRST_HALF, SECOND_HALF
    half_day_dates: Mapped[list[date] | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    # Relationships
    employee: Mapped[Employee] = relationship("Employee", lazy="select")
    approved_by: Mapped[User | None] = relationship("User", foreign_keys=[approved_by_id], lazy="select")
    reviewed_by: Mapped[User | None] = relationship("User", foreign_keys=[reviewed_by_id], lazy="select")
    attachments: Mapped[list[LeaveAttachment]] = relationship("LeaveAttachment", back_populates="leave_request", cascade="all, delete-orphan", lazy="select")

    @property
    def employee_name(self) -> str:
        """Resolve full name of the employee."""
        if self.employee:
            first = self.employee.first_name or ""
            last = self.employee.last_name or ""
            name = f"{first} {last}".strip()
            return name if name else "Employee"
        return "Employee"

    @property
    def employee_code(self) -> str | None:
        """Resolve employee code of the employee."""
        if self.employee:
            return getattr(self.employee, "employee_id", None)
        return None

    @property
    def department(self) -> str | None:
        """Resolve department name (not ID) of the employee."""
        if self.employee:
            dep_rel = getattr(self.employee, "department_rel", None)
            if dep_rel:
                dept_name = getattr(dep_rel, "department_name", None) or getattr(dep_rel, "name", None)
                if dept_name:
                    return dept_name
            return getattr(self.employee, "department", None)
        return None

    @property
    def reviewed_by_name(self) -> str | None:
        """Resolve full name of the reviewer."""
        if self.reviewed_by:
            full_name = getattr(self.reviewed_by, "name", None)
            if full_name:
                cleaned = str(full_name).strip()
                if cleaned:
                    return cleaned
            first = getattr(self.reviewed_by, "first_name", None) or ""
            last = getattr(self.reviewed_by, "last_name", None) or ""
            name = f"{first} {last}".strip()
            return name if name else None
        return None


class LeaveBalanceTransaction(Base):
    """Immutable identity for one leave balance debit or restoration."""

    __tablename__ = "leave_balance_transactions"
    __table_args__ = (
        UniqueConstraint("leave_request_id", "operation", name="uq_leave_balance_transaction_operation"),
        Index("ix_leave_balance_transactions_company_employee", "company_id", "employee_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id"), nullable=False)
    employee_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("employees.id"), nullable=False)
    leave_request_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("leave_requests.id"), nullable=False)
    actor_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    operation: Mapped[str] = mapped_column(String(24), nullable=False)
    days: Mapped[Decimal] = mapped_column(Numeric(6, 1), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class LeaveReviewEvent(Base):
    """Durable review history; one event for each final outcome."""

    __tablename__ = "leave_review_events"
    __table_args__ = (UniqueConstraint("leave_request_id", "outcome", name="uq_leave_review_event_outcome"),)

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id"), nullable=False)
    leave_request_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("leave_requests.id"), nullable=False)
    actor_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CompOffLedger(Base):
    """Compensatory-off credit, availment, lapse and encashment ledger."""

    __tablename__ = "comp_off_ledgers"
    __table_args__ = (
        Index("ix_comp_off_company_employee", "company_id", "employee_id"),
        Index("ix_comp_off_status_expiry", "status", "expiry_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    worked_date: Mapped[date] = mapped_column(Date, nullable=False)
    worked_hours: Mapped[Decimal] = mapped_column(Numeric(7, 2), nullable=False, default=Decimal("0"))
    credit_days: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False, default=Decimal("0"))
    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="EARNED", server_default=text("'EARNED'")
    )  # EARNED/AVAILABLE | AVAILED | ENCASHED | EXPIRED/LAPSED
    encashment_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    encashed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    availed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    remarks: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    worked_on = synonym("worked_date")
    comp_off_date = synonym("worked_date")
    credited_days = synonym("credit_days")
    expires_on = synonym("expiry_date")
    encashment_paise = synonym("encashment_amount_paise")
    amount_paise = synonym("encashment_amount_paise")
    encashment_date = synonym("encashed_at")

    STATUSES = frozenset({"EARNED", "AVAILABLE", "AVAILED", "ENCASHED", "EXPIRED", "LAPSED"})


class LeaveAttachment(Base):
    """Attachment for leave request supporting documents."""

    __tablename__ = "leave_attachments"
    __table_args__ = (
        Index("ix_leave_attachments_leave_request", "leave_request_id"),
        Index("ix_leave_attachments_uploaded_by", "uploaded_by_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    leave_request_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("leave_requests.id", ondelete="CASCADE"), nullable=False
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)  # Stored filename
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)  # User-provided filename
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    file_path: Mapped[str] = mapped_column(String(500), nullable=False)
    uploaded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="SET NULL"), nullable=True
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_medical: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    leave_request: Mapped[LeaveRequest] = relationship("LeaveRequest", back_populates="attachments", lazy="select")
    uploaded_by: Mapped[Employee | None] = relationship("Employee", lazy="select")
