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


class LeavePolicyVersion(Base):
    """Historical version of a leave policy for audit trail."""
    
    __tablename__ = "leave_policy_versions"
    __table_args__ = (
        Index("ix_leave_policy_versions_policy", "leave_policy_id"),
        Index("ix_leave_policy_versions_company", "company_id"),
    )
    
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    leave_policy_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("leave_policies.id", ondelete="CASCADE"), nullable=False)
    
    # Snapshot of policy fields at this version
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    days_allowed: Mapped[float] = mapped_column(Numeric(5, 2), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255))
    leave_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    auto_approve_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    max_auto_approve_days: Mapped[float] = mapped_column(Numeric(6, 2), nullable=False, default=3)
    min_advance_notice_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_team_absent_pct: Mapped[float] = mapped_column(Numeric(5, 2), nullable=False, default=100)
    check_holiday_roster_clash: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sandwich_rule_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    
    # Version metadata
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    changed_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    change_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    
    # Relationships
    company: Mapped[Company] = relationship("Company", lazy="select")
    leave_policy: Mapped[LeavePolicy] = relationship("LeavePolicy", lazy="select")
    changed_by_user: Mapped[object] = relationship("User", lazy="select")


class EmployeeLeavePolicyHistory(Base):
    """Historical record of employee leave policy changes for audit trail."""
    
    __tablename__ = "employee_leave_policy_history"
    __table_args__ = (
        Index("ix_employee_leave_policy_history_employee", "employee_id"),
        Index("ix_employee_leave_policy_history_company", "company_id"),
        Index("ix_employee_leave_policy_history_policy", "employee_leave_policy_id"),
    )
    
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    employee_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False)
    employee_leave_policy_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("employee_leave_policies.id", ondelete="CASCADE"), nullable=False)
    
    # Snapshot of fields at time of change
    leave_type: Mapped[str] = mapped_column(String(50), nullable=False)
    total_days: Mapped[Decimal] = mapped_column(Numeric(6, 1), nullable=False)
    used_days: Mapped[Decimal] = mapped_column(Numeric(6, 1), nullable=False)
    carry_forward: Mapped[bool] = mapped_column(Boolean, nullable=False)
    auto_approve_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    max_auto_approve_days: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    min_advance_notice_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_team_absent_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    check_holiday_roster_clash: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    sandwich_rule_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    encashable: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    encashable_days: Mapped[Decimal | None] = mapped_column(Numeric(6, 1), nullable=True)
    encashment_base: Mapped[str] = mapped_column(String(10), nullable=False, default="BASIC")
    encashment_divisor: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    effective_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    
    # Change metadata
    changed_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    change_type: Mapped[str] = mapped_column(String(20), nullable=False)  # CREATED, UPDATED, DELETED, USED, REFUNDED
    change_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    related_leave_request_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("leave_requests.id", ondelete="SET NULL"), nullable=True)
    
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    
    # Relationships
    company: Mapped[Company] = relationship("Company", lazy="select")
    employee: Mapped[Employee] = relationship("Employee", lazy="select")
    employee_leave_policy: Mapped[EmployeeLeavePolicy] = relationship("EmployeeLeavePolicy", lazy="select")
    changed_by_user: Mapped[object] = relationship("User", lazy="select")
    related_leave_request: Mapped[object] = relationship("LeaveRequest", lazy="select")


__all__ = ["LeavePolicyAssignmentRule", "EmployeeLeavePolicyAssignment", "LeavePolicyVersion", "EmployeeLeavePolicyHistory"]
