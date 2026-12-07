"""Leave Policy Assignment models for dynamic policy resolution."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, UniqueConstraint, func, text, JSON
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if __name__:
    from app.models.company import Company
    from app.models.employee import Employee
    from app.models.onboarding import LeavePolicy


class LeavePolicyAssignmentRule(Base):
    """Rule for assigning company leave policy templates to employees."""

    __tablename__ = "leave_policy_assignment_rules"
    __table_args__ = (
        Index("ix_leave_policy_assignment_rules_company", "company_id"),
        Index("ix_leave_policy_assignment_rules_leave_policy", "leave_policy_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    leave_policy_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("leave_policies.id", ondelete="CASCADE"), nullable=False)
    
    # Assignment criteria (all optional - None means "match any")
    department: Mapped[str | None] = mapped_column(String(100), nullable=True)
    designation: Mapped[str | None] = mapped_column(String(100), nullable=True)
    employment_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    work_location: Mapped[str | None] = mapped_column(String(100), nullable=True)
    branch_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("branches.id", ondelete="SET NULL"), nullable=True)
    
    # Priority for conflict resolution (higher = more specific)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    
    # Effective date range
    effective_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    # Relationships
    company: Mapped[Company] = relationship("Company", lazy="select")
    leave_policy: Mapped[LeavePolicy] = relationship("LeavePolicy", lazy="select")
    branch: Mapped[object] = relationship("Branch", lazy="select")  # Branch model reference


class EmployeeLeavePolicyAssignment(Base):
    """Record of a leave policy assigned to a specific employee (audit trail)."""

    __tablename__ = "employee_leave_policy_assignments"
    __table_args__ = (
        Index("ix_employee_leave_policy_assignments_employee", "employee_id"),
        Index("ix_employee_leave_policy_assignments_company", "company_id"),
        UniqueConstraint("employee_id", "leave_policy_id", "effective_from", name="uq_emp_leave_policy_assignment"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    employee_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False)
    leave_policy_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("leave_policies.id", ondelete="CASCADE"), nullable=False)
    assignment_rule_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("leave_policy_assignment_rules.id", ondelete="SET NULL"), nullable=True)
    
    # The actual allocated days (may differ from template due to proration)
    allocated_days: Mapped[Decimal] = mapped_column(Numeric(6, 1), nullable=False)
    
    # Assignment metadata
    assigned_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    assignment_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_manual_override: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    # Relationships
    company: Mapped[Company] = relationship("Company", lazy="select")
    employee: Mapped[Employee] = relationship("Employee", lazy="select")
    leave_policy: Mapped[LeavePolicy] = relationship("LeavePolicy", lazy="select")
    assignment_rule: Mapped[LeavePolicyAssignmentRule | None] = relationship("LeavePolicyAssignmentRule", lazy="select")
    assigned_by_user: Mapped[object] = relationship("User", lazy="select")


__all__ = ["LeavePolicyAssignmentRule", "EmployeeLeavePolicyAssignment"]
