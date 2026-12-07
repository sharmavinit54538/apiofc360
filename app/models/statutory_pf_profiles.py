"""Persisted PF Form 11, International Worker CoC, and Higher Pension Authorization models."""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TenantMixin, TimestampMixin


class EmployeeForm11Declaration(TenantMixin, TimestampMixin, Base):
    """EPFO Form 11 membership history declaration and verification ledger."""

    __tablename__ = "employee_form11_declarations"
    __table_args__ = (
        UniqueConstraint("company_id", "employee_id", name="uq_form11_company_employee"),
        Index("ix_form11_emp_status", "employee_id", "verification_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    declaration_date: Mapped[date] = mapped_column(Date, nullable=False, default=date.today)
    previous_epf_member: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    previous_eps_member: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    previous_uan: Mapped[str | None] = mapped_column(String(20), nullable=True)
    previous_exit_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    scheme_certificate_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ppo_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    joining_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    joining_wages_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    is_first_time_employment: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    excluded_employee_status: Mapped[str] = mapped_column(
        String(40), nullable=False, default="NONE", server_default=text("'NONE'")
    )  # NONE | ABOVE_CEILING_NEVER_MEMBER | WITHDRAWN_FULL_SETTLEMENT | POST_58_WITHDRAWN
    is_international_worker: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    country_of_origin: Mapped[str | None] = mapped_column(String(60), nullable=True)
    evidence_ref: Mapped[str | None] = mapped_column(String(120), nullable=True)
    verification_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )  # PENDING | VERIFIED | REJECTED
    verified_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    remarks: Mapped[str | None] = mapped_column(Text, nullable=True)


class EmployeeInternationalWorkerProfile(TenantMixin, TimestampMixin, Base):
    """EPF Para 83 International Worker & bilateral SSA Certificate of Coverage record."""

    __tablename__ = "employee_international_worker_profiles"
    __table_args__ = (
        UniqueConstraint("company_id", "employee_id", name="uq_iw_profile_company_employee"),
        Index("ix_iw_profile_emp_coc", "employee_id", "coc_valid_to"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    nationality: Mapped[str] = mapped_column(String(60), nullable=False)
    passport_country: Mapped[str] = mapped_column(String(60), nullable=False)
    passport_expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    ssa_country_code: Mapped[str | None] = mapped_column(String(10), nullable=True)
    has_certificate_of_coverage: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    coc_number: Mapped[str | None] = mapped_column(String(80), nullable=True)
    coc_issuing_country: Mapped[str | None] = mapped_column(String(60), nullable=True)
    coc_valid_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    coc_valid_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    exemption_scope: Mapped[str] = mapped_column(
        String(40), nullable=False, default="NONE", server_default=text("'NONE'")
    )  # NONE | EXEMPT_EPF_AND_EPS | EXEMPT_EPS_ONLY
    legal_review_status: Mapped[str] = mapped_column(
        String(40), nullable=False, default="PENDING_REVIEW", server_default=text("'PENDING_REVIEW'")
    )  # PENDING_REVIEW | APPROVED | JUDICIAL_REVIEW_HOLD
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    legal_notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class PfHigherWageAuthorization(TenantMixin, TimestampMixin, Base):
    """Independent EPF Para 26(6) / EPS Para 11(4) joint option & EPFO approval evidence."""

    __tablename__ = "pf_higher_wage_authorizations"
    __table_args__ = (
        UniqueConstraint(
            "company_id", "employee_id", "authorization_type", "effective_from",
            name="uq_pf_higher_wage_auth_emp_type_eff",
        ),
        Index("ix_pf_higher_wage_auth_emp_status", "employee_id", "epfo_approval_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    authorization_type: Mapped[str] = mapped_column(
        String(30), nullable=False
    )  # EPF_ONLY | EPS_JOINT_OPTION | EPF_AND_EPS
    employee_consent_ref: Mapped[str | None] = mapped_column(String(120), nullable=True)
    employee_consented_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    employer_auth_ref: Mapped[str | None] = mapped_column(String(120), nullable=True)
    employer_authorized_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    employer_authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    epfo_joint_option_ref: Mapped[str | None] = mapped_column(String(120), nullable=True)
    epfo_approval_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="DRAFT", server_default=text("'DRAFT'")
    )  # DRAFT | EMPLOYEE_CONSENTED | EMPLOYER_APPROVED | EPFO_APPROVED | REJECTED | EXPIRED | REVOKED
    epfo_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_pre_2014_continuous_member: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    additional_eps_1_16_pct_applicable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
