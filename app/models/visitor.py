"""Visitor management ORM model."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.employee import Employee


class Visitor(Base):
    """Facility visitor registration and check-in/check-out log."""

    __tablename__ = "visitors"
    __table_args__ = (
        Index("ix_visitors_company_status", "company_id", "status"),
        Index("ix_visitors_host_employee", "host_employee_id"),
        Index("ix_visitors_scheduled_at", "scheduled_at"),
        ForeignKeyConstraint(
            ["company_id", "host_employee_id"],
            ["employees.company_id", "employees.id"],
            name="fk_visitors_company_host_employee",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('scheduled', 'checked_in', 'checked_out', 'cancelled')",
            name="ck_visitors_status_valid",
        ),
        CheckConstraint(
            "(status != 'checked_in' OR checked_in_at IS NOT NULL)",
            name="ck_visitors_checked_in_ts",
        ),
        CheckConstraint(
            "(status != 'checked_out' OR (checked_in_at IS NOT NULL AND checked_out_at IS NOT NULL AND checked_out_at >= checked_in_at))",
            name="ck_visitors_checked_out_ts",
        ),
        CheckConstraint(
            "(status NOT IN ('scheduled', 'cancelled') OR checked_out_at IS NULL)",
            name="ck_visitors_scheduled_cancelled_ts",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    contact: Mapped[str] = mapped_column(String(100), nullable=False)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    host_employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="RESTRICT"), nullable=False
    )
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    organization: Mapped[str | None] = mapped_column(String(200), nullable=True)
    vehicle_number: Mapped[str | None] = mapped_column(String(50), nullable=True)
    id_proof_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    id_proof_number: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="scheduled", server_default="scheduled")
    checked_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    checked_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    checked_in_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    checked_out_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    host_employee: Mapped["Employee"] = relationship("Employee", foreign_keys=[host_employee_id], lazy="select")


class VisitorIdempotencyKey(Base):
    """Tenant- and requester-scoped idempotency record for visitor registration."""

    __tablename__ = "visitor_idempotency_keys"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "requester_id",
            "idempotency_key",
            name="uq_visitor_idempotency_tenant_user_key",
        ),
        Index("ix_visitor_idempotency_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    requester_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    visitor_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("visitors.id", ondelete="CASCADE"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
