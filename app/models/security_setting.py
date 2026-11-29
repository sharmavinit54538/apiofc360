"""SQLAlchemy models for Enterprise Payroll Security Management System."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional, List

from sqlalchemy import (
    Boolean, DateTime, ForeignKey, Index, Integer,
    Numeric, String, UniqueConstraint, JSON, Text, func, text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class SecurityRole(Base):
    """Configurable RBAC Role Entity (tenant-scoped)."""
    __tablename__ = "security_roles"
    __table_args__ = (
        Index("ix_security_roles_company_id", "company_id"),
        UniqueConstraint("company_id", "role_code", name="uq_security_roles_company_id_role_code"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True)
    reconciliation_needed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    reconciliation_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    role_name: Mapped[str] = mapped_column(String(100), nullable=False)
    role_code: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_system_role: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class SecurityPermission(Base):
    """Granular Action Permission Definition."""
    __tablename__ = "security_permissions"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    module_name: Mapped[str] = mapped_column(String(50), nullable=False) # PAYROLL | EMPLOYEES | COMPLIANCE | SETTINGS
    action_name: Mapped[str] = mapped_column(String(50), nullable=False) # VIEW | CREATE | UPDATE | DELETE | APPROVE | EXPORT
    permission_code: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)


class RolePermission(Base):
    """Mapping between SecurityRole and SecurityPermission."""
    __tablename__ = "role_permissions"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    role_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("security_roles.id", ondelete="CASCADE"), nullable=False)
    permission_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("security_permissions.id", ondelete="CASCADE"), nullable=False)


class SecurityPolicy(Base):
    """Global Enterprise Security Policy settings (one per company)."""
    __tablename__ = "security_policies"
    __table_args__ = (
        Index("ix_security_policies_company_id", "company_id"),
        Index(
            "uq_security_policies_company_id_not_null",
            "company_id",
            unique=True,
            postgresql_where=text("company_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True)
    reconciliation_needed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    reconciliation_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    session_timeout_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=30, server_default=text("30"))
    idle_timeout_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=15, server_default=text("15"))
    max_concurrent_sessions: Mapped[int] = mapped_column(Integer, nullable=False, default=3, server_default=text("3"))

    min_password_length: Mapped[int] = mapped_column(Integer, nullable=False, default=12, server_default=text("12"))
    require_uppercase: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    require_lowercase: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    require_numbers: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    require_special_chars: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))

    mfa_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    aes_256_encryption_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    mask_salary_non_payroll: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))

    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class UserSession(Base):
    """Active User Web Sessions Monitor."""
    __tablename__ = "user_sessions"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_email: Mapped[str] = mapped_column(String(100), nullable=False)
    device_info: Mapped[str] = mapped_column(String(255), nullable=False)
    browser: Mapped[str] = mapped_column(String(100), nullable=False)
    ip_address: Mapped[str] = mapped_column(String(50), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    login_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_activity: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class IPWhitelist(Base):
    """Corporate Network IP Whitelist (tenant-scoped)."""
    __tablename__ = "ip_whitelist"
    __table_args__ = (
        Index("ix_ip_whitelist_company_id", "company_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True)
    reconciliation_needed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    reconciliation_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    ip_address_or_range: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class SecurityAuditLog(Base):
    """Immutable Security Event Audit Trail (tenant-scoped)."""
    __tablename__ = "security_audit_logs"
    __table_args__ = (
        Index("ix_security_audit_logs_company_id", "company_id"),
        Index("ix_security_audit_logs_company_created", "company_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True)
    action: Mapped[str] = mapped_column(String(50), nullable=False)
    actor: Mapped[str] = mapped_column(String(100), nullable=False)
    details: Mapped[str] = mapped_column(Text, nullable=False)
    ip_address: Mapped[str | None] = mapped_column(String(50), nullable=True)
    browser: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reconciliation_needed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    reconciliation_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class SecurityAlert(Base):
    """Real-time Security Alerts."""
    __tablename__ = "security_alerts"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    alert_type: Mapped[str] = mapped_column(String(50), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False, default="HIGH") # LOW | MEDIUM | HIGH | CRITICAL
    message: Mapped[str] = mapped_column(Text, nullable=False)
    is_resolved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
