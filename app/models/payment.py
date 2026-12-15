"""Payment and Transaction database models for Razorpay Gateway Integration."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum
import uuid

from sqlalchemy import BigInteger, Index, String, DateTime, func, Text, Float, Integer, ForeignKey, JSON, Numeric, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class PaymentStatus(str, Enum):
    """Payment transaction lifecycle statuses."""
    CREATED = "CREATED"
    PENDING = "PENDING"
    AUTHORIZED = "AUTHORIZED"
    CAPTURED = "CAPTURED"
    FAILED = "FAILED"
    REFUNDED = "REFUNDED"
    CANCELLED = "CANCELLED"


class PaymentTransaction(Base):
    """Immutable & auditable payment transaction records for Razorpay gateway."""

    __tablename__ = "payment_transactions"
    __table_args__ = (
        Index(
            "uq_payment_transactions_company_checkout_ref",
            "company_id",
            "checkout_reference",
            unique=True,
            postgresql_where=text("checkout_reference IS NOT NULL"),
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
        index=True,
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    plan_id: Mapped[str] = mapped_column(String(100), nullable=False)
    plan_code: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    plan_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    checkout_reference: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    receipt: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True, index=True)
    employee_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    billing_cycle: Mapped[str] = mapped_column(String(50), nullable=False, default="monthly", server_default=text("'monthly'"))

    razorpay_order_id: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        unique=True,
        index=True,
    )
    razorpay_payment_id: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        unique=True,
        index=True,
    )
    razorpay_signature: Mapped[str | None] = mapped_column(String(255), nullable=True)

    base_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    discount_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default=text("0.00"),
    )
    tax_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default=text("0.00"),
    )
    total_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR", server_default=text("'INR'"))

    status: Mapped[str] = mapped_column(String(50), nullable=False, default=PaymentStatus.CREATED.value, server_default=text("'CREATED'"), index=True)
    gateway_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    payment_method: Mapped[str | None] = mapped_column(String(50), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    payment_metadata: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    # Relationships
    company = relationship("Company", backref="payment_transactions", lazy="selectin")
    user = relationship("User", backref="payment_transactions", lazy="selectin")
