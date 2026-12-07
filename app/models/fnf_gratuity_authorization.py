"""Append-only finance entitlement decisions; not bank payment records."""
from datetime import datetime
from uuid import UUID, uuid4
from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, JSON, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column
from app.db.base import Base


class FnfGratuityAuthorization(Base):
    __tablename__ = 'fnf_gratuity_authorizations'
    __table_args__ = (
        UniqueConstraint('company_id', 'settlement_id', 'reviewed_at', name='uq_fnf_gratuity_review'),
        CheckConstraint('amount_paise > 0 AND uncapped_amount_paise >= amount_paise AND statutory_cap_paise >= amount_paise AND wage_paise > 0', name='ck_fnf_gratuity_amounts'),
    )
    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    company_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey('companies.id', ondelete='RESTRICT'), nullable=False)
    employee_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey('employees.id', ondelete='RESTRICT'), nullable=False)
    settlement_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey('full_and_final_settlements.id', ondelete='RESTRICT'), nullable=False)
    actor_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey('users.id', ondelete='RESTRICT'), nullable=False)
    actor_role: Mapped[str] = mapped_column(String(50), nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    snapshot_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    wage_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    uncapped_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    statutory_cap_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    evidence: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
