"""SQLAlchemy models for Payroll Module (v1 & v2).

Includes:
- PayrollPeriod: Pay cycles/periods definition
- PayrollRunEmployee: Employee-level calculations and validation for a payroll run
- PayComponent: Earnings, deductions, statutory, employer contributions
- Compensation: Current employee CTC structure in paise
- CompensationRevision: CTC revision requests with approval workflow
- VariableInput: Variable pay (overtime, bonus, incentives, reimbursements, LOP)
- PaymentBatch: Payment batches for disbursement
- PaymentBatchItem: Line items per employee in a payment batch
- PaymentBatchBankFile: Bank advice export files (HDFC, ICICI, SBI, Generic NEFT)
- FullAndFinalSettlement: F&F settlement records and approval workflow
- ProvisionSlip: Provision payslips for review
- CompanyBankAccount: Organization bank accounts for salary payouts
- PayrollReportExport: Async report generation tracker
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Optional

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKeyConstraint,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    JSON,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship, synonym

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.company import Company
    from app.models.employee import Employee
    from app.models.payroll import PayrollRun
    from app.models.user import User


class PayrollPeriod(Base):
    """Payroll Period defining calendar boundaries and pay dates for a company.
    Canonical period entity - all FKs point to this table.
    """

    __tablename__ = "payroll_periods"
    __table_args__ = (
        Index("ix_payroll_periods_company_id", "company_id"),
        Index("ix_payroll_periods_dates", "start_date", "end_date"),
        UniqueConstraint("company_id", "legal_entity_id", "period_month", "period_year", name="uq_period_company_month_year", postgresql_nulls_not_distinct=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=True,
    )
    legal_entity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("legal_entities.id", ondelete="RESTRICT"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    pay_date: Mapped[date] = mapped_column(Date, nullable=False)
    processing_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    payment_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    period_month: Mapped[int] = mapped_column(Integer, nullable=False)
    period_year: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="OPEN", server_default=text("'OPEN'")
    )  # OPEN | LOCKED | PROCESSING | CLOSED | VOID
    is_locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    locked_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Attendance cut-off is deliberately separate from the payroll lock.  HR can
    # still prepare a run after attendance closes, while retrospective changes
    # are routed through the arrear ledger instead of silently changing a paid
    # period.
    regularisation_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attendance_locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attendance_locked_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    unlock_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    remarks: Mapped[str | None] = mapped_column(String(500), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    runs: Mapped[list["PayrollRun"]] = relationship(
        "PayrollRun", back_populates="period", cascade="all, delete-orphan", lazy="select"
    )
    # `variable_inputs.period_id` is a soft reference (no DB-level FK), so the
    # join condition and foreign-key side must be declared explicitly.
    variable_inputs: Mapped[list["VariableInput"]] = relationship(
        "VariableInput",
        back_populates="period",
        primaryjoin="PayrollPeriod.id == foreign(VariableInput.period_id)",
        cascade="all, delete-orphan",
        lazy="select",
    )


class PayrollRunEmployee(Base):
    """Employee-level calculation summary and validation issues for a Payroll Run."""

    __tablename__ = "payroll_run_employees"
    __table_args__ = (
        UniqueConstraint("run_id", "employee_id", name="uq_run_employee"),
        Index("ix_run_employees_run_id", "run_id"),
        Index("ix_run_employees_employee_id", "employee_id"),
        Index("ix_run_employees_company_id", "company_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("payroll_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="CASCADE"),
        nullable=False,
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=True,
    )

    gross_earnings_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    total_deductions_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    net_pay_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    gross_base_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    total_deductions_base_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    net_base_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))

    paid_days: Mapped[Decimal] = mapped_column(
        Numeric(5, 1), nullable=False, default=Decimal("30.0"), server_default=text("30.0")
    )
    lop_days: Mapped[Decimal] = mapped_column(
        Numeric(5, 1), nullable=False, default=Decimal("0.0"), server_default=text("0.0")
    )

    validation_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="VALID", server_default=text("'VALID'")
    )  # VALID | WARNING | ERROR
    validation_messages: Mapped[list | None] = mapped_column(JSON, nullable=True)

    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )  # PENDING | PROCESSED | HELD | EXCLUDED

    earnings_breakup: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    deductions_breakup: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    attendance_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    applied_inputs_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    compensation_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    run: Mapped["PayrollRun"] = relationship(
        "PayrollRun", back_populates="run_employees", lazy="select"
    )
    employee: Mapped["Employee"] = relationship("Employee", lazy="select")


class PayComponent(Base):
    """Company-wide Pay Component catalog (Earnings, Deductions, Statutory)."""

    __tablename__ = "pay_components"
    __table_args__ = (
        Index("ix_pay_components_company_id", "company_id"),
        Index("ix_pay_components_code", "code"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=True,
    )
    code: Mapped[str] = mapped_column(String(50), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    type: Mapped[str] = mapped_column(
        String(30), nullable=False
    )  # earning | deduction | employer_contribution
    taxable: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    statutory: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    calculation_method: Mapped[str] = mapped_column(
        String(30), nullable=False, default="flat", server_default=text("'flat'")
    )  # flat | percentage_of_basic | percentage_of_ctc | formula
    default_percentage: Mapped[Decimal | None] = mapped_column(
        Numeric(7, 4), nullable=True
    )
    formula_expr: Mapped[str | None] = mapped_column(String(255), nullable=True)
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False, default=date.today)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class Compensation(Base):
    """Employee's active annual compensation in integer paise."""

    __tablename__ = "compensations"
    __table_args__ = (
        Index("ix_compensations_employee_id", "employee_id"),
        Index("ix_compensations_company_id", "company_id"),
        Index("ix_compensations_company_emp_eff", "company_id", "employee_id", "effective_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="CASCADE"),
        nullable=False,
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=True,
    )

    ctc_annual_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    basic_monthly_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    hra_monthly_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    special_allowance_monthly_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    ctc_calculation_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, default="LEGACY_GROSS_EQUIVALENT", server_default=text("'LEGACY_GROSS_EQUIVALENT'")
    )
    annual_gross_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    employer_cost_annual_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    employer_pf_monthly_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    employer_esi_monthly_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    employer_gratuity_monthly_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR", server_default=text("'INR'"))
    fx_rate_to_inr: Mapped[Decimal] = mapped_column(Numeric(20, 8), nullable=False, default=Decimal("1"), server_default=text("1"))

    effective_date: Mapped[date] = mapped_column(Date, nullable=False, default=date.today)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    revision_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="ACTIVE", server_default=text("'ACTIVE'")
    )  # ACTIVE | SCHEDULED | SUPERSEDED | INACTIVE
    remarks: Mapped[str | None] = mapped_column(String(500), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    employee: Mapped["Employee"] = relationship("Employee", lazy="select")


class CompensationRevision(Base):
    """Pending or finalized salary revision requests with approval workflow."""

    __tablename__ = "compensation_revisions"
    __table_args__ = (
        Index("ix_comp_revisions_employee_id", "employee_id"),
        Index("ix_comp_revisions_company_id", "company_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="CASCADE"),
        nullable=False,
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=True,
    )

    current_ctc_annual_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    new_ctc_annual_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str] = mapped_column(String(255), nullable=False)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)

    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )  # PENDING | APPROVED | REJECTED

    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    remarks: Mapped[str | None] = mapped_column(String(500), nullable=True)

    rejected_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    employee: Mapped["Employee"] = relationship("Employee", lazy="select")


class VariableInput(Base):
    """Variable pay inputs (overtime, bonuses, reimbursements, deductions, LOP)."""

    __tablename__ = "variable_inputs"
    __table_args__ = (
        Index("ix_variable_inputs_employee_id", "employee_id"),
        Index("ix_variable_inputs_period_id", "period_id"),
        Index("ix_variable_inputs_company_id", "company_id"),
        Index("ix_variable_inputs_type", "type"),
        # Matches the deployed P-12 index used by run calculation and approval.
        Index("ix_variable_inputs_company_period_status", "company_id", "period_id", "status"),
        Index(
            "uq_variable_input_company_source",
            "company_id",
            "period_id",
            "employee_id",
            "type",
            "source_reference",
            unique=True,
            postgresql_where=text("source_reference IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Soft reference to `payroll_periods.id` (no DB-level FK on purpose):
    # variable pay — overtime, reimbursements, LOP — is routinely captured before
    # the payroll period for that month has been opened, so the row must be
    # storable while the period is still absent.  `PayrollRunService` joins on
    # equality, so an unresolvable reference simply stays out of a run until the
    # period exists.
    period_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=True,
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=True,
    )

    type: Mapped[str] = mapped_column(
        String(30), nullable=False
    )  # overtime | bonus | incentive | commission | reimbursement | deduction | advance_recovery | lop | other
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    units: Mapped[Decimal | None] = mapped_column(Numeric(8, 2), nullable=True)
    rate_per_unit_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    description: Mapped[str] = mapped_column(String(500), nullable=False)

    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )  # PENDING | APPROVED | REJECTED

    is_locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    source: Mapped[str | None] = mapped_column(String(50), nullable=True)
    source_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)
    pay_component_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("pay_components.id", ondelete="SET NULL"),
        nullable=True,
    )
    effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)

    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    remarks: Mapped[str | None] = mapped_column(String(500), nullable=True)

    rejected_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    employee: Mapped["Employee"] = relationship("Employee", lazy="select")
    period: Mapped["PayrollPeriod"] = relationship(
        "PayrollPeriod",
        back_populates="variable_inputs",
        primaryjoin="PayrollPeriod.id == foreign(VariableInput.period_id)",
        lazy="select",
    )


class PaymentBatch(Base):
    """Payment disbursement batch created from a finalized payroll run."""

    __tablename__ = "payment_batches"
    __table_args__ = (
        Index("ix_payment_batches_company_id", "company_id"),
        Index("ix_payment_batches_run_id", "run_id"),
        UniqueConstraint("company_id", "run_id", "operation_key", name="uq_payment_batch_operation", postgresql_nulls_not_distinct=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=True,
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("payroll_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    period_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("payroll_periods.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    batch_number: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    operation_key: Mapped[str] = mapped_column(String(100), nullable=False, default="INITIAL", server_default=text("'INITIAL'"))
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_account_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    payment_mode: Mapped[str] = mapped_column(
        String(30), nullable=False, default="NEFT", server_default=text("'NEFT'")
    )  # NEFT | RTGS | IMPS | CHEQUE | CASH (UPI disabled)
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, default="INR", server_default=text("'INR'")
    )

    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="DRAFT", server_default=text("'DRAFT'")
    )  # DRAFT | VALIDATING | VALIDATION_FAILED | VALIDATED | PENDING_APPROVAL | APPROVED | REJECTED | FILE_GENERATED | SUBMITTED | PROCESSING | PARTIAL | PAID | FAILED | RECONCILED

    gross_amount_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    held_amount_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    total_amount_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    paid_amount_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    failed_amount_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    total_records: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

    bank_reference_number: Mapped[str | None] = mapped_column(String(100), nullable=True)
    submission_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    bank_file_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("payment_batch_bank_files.id", ondelete="SET NULL", use_alter=True, name="fk_payment_batches_bank_file_id"),
        nullable=True,
    )
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # Maker-checker (dual control) attribution: who created the batch and who
    # processed/submitted it.  Neither may also approve it.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    processed_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reconciled_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    remarks: Mapped[str | None] = mapped_column(String(500), nullable=True)

    rejected_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    retry_of_batch_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payment_batches.id", ondelete="SET NULL"), nullable=True
    )
    provider_code: Mapped[str | None] = mapped_column(String(40), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    items: Mapped[list["PaymentBatchItem"]] = relationship(
        "PaymentBatchItem", back_populates="batch", cascade="all, delete-orphan", lazy="select",
        foreign_keys="PaymentBatchItem.batch_id",
    )
    bank_files: Mapped[list["PaymentBatchBankFile"]] = relationship(
        "PaymentBatchBankFile", back_populates="batch", cascade="all, delete-orphan", lazy="select",
        foreign_keys="PaymentBatchBankFile.batch_id",
    )
    run: Mapped["PayrollRun"] = relationship("PayrollRun", lazy="select")
    period: Mapped["PayrollPeriod | None"] = relationship("PayrollPeriod", lazy="select", foreign_keys=[period_id])


class PaymentBatchItem(Base):
    """Disbursement line item per employee in a payment batch."""

    __tablename__ = "payment_batch_items"
    __table_args__ = (
        Index("ix_payment_batch_items_batch_id", "batch_id"),
        Index("ix_payment_batch_items_employee_id", "employee_id"),
        UniqueConstraint("batch_id", "employee_id", name="uq_payment_batch_employee"),
        UniqueConstraint("retry_source_item_id", name="uq_payment_retry_source"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    batch_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("payment_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="CASCADE"),
        nullable=False,
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=True,
    )

    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    retry_source_item_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payment_batch_items.id", ondelete="RESTRICT"), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )  # PENDING | HELD | RELEASED | SUCCESS | FAILED | RETRIED

    hold_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    held_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    held_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    account_number: Mapped[str | None] = mapped_column(String(50), nullable=True)
    ifsc_code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    account_holder_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    bank_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    transaction_ref: Mapped[str | None] = mapped_column(String(100), nullable=True)
    payment_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)
    utr_number: Mapped[str | None] = mapped_column(String(100), nullable=True)
    cheque_number: Mapped[str | None] = mapped_column(String(60), nullable=True)
    cheque_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    cash_voucher_number: Mapped[str | None] = mapped_column(String(80), nullable=True)
    payment_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reconciliation_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )
    repayout_batch_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payment_batches.id", ondelete="SET NULL"), nullable=True
    )
    failure_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    remarks: Mapped[str | None] = mapped_column(String(500), nullable=True)
    retry_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    last_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    provider_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    provider_payout_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    batch: Mapped["PaymentBatch"] = relationship(
        "PaymentBatch", back_populates="items", lazy="select", foreign_keys=[batch_id]
    )
    employee: Mapped["Employee"] = relationship("Employee", lazy="select")


class PaymentBatchBankFile(Base):
    """Bank file format export generated for a payment batch."""

    __tablename__ = "payment_batch_bank_files"
    __table_args__ = (
        Index("ix_batch_bank_files_batch_id", "batch_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    batch_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("payment_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=True,
    )

    file_format: Mapped[str] = mapped_column(
        String(30), nullable=False
    )  # HDFC_CSV | ICICI_EXCEL | SBI_TXT | GENERIC_NEFT_CSV
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    file_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    file_size_bytes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    sha256_checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    generated_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="GENERATED", server_default=text("'GENERATED'")
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    batch: Mapped["PaymentBatch"] = relationship(
        "PaymentBatch", back_populates="bank_files", lazy="select", foreign_keys=[batch_id]
    )


class FullAndFinalSettlement(Base):
    """Full & Final Settlement for exiting employees."""

    __tablename__ = "full_and_final_settlements"
    __table_args__ = (
        Index("ix_fnf_settlements_employee_id", "employee_id"),
        Index("ix_fnf_settlements_company_id", "company_id"),
        Index("ix_fnf_company_status", "company_id", "status"),
        Index(
            "uq_full_and_final_settlements_exit_id",
            "exit_id",
            unique=True,
            postgresql_where=text("exit_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="CASCADE"),
        nullable=False,
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=True,
    )

    resignation_date: Mapped[date] = mapped_column(Date, nullable=False)
    last_working_date: Mapped[date] = mapped_column(Date, nullable=False)
    exit_type: Mapped[str] = mapped_column(
        String(30), nullable=False
    )  # resignation | termination | retirement | layoff | contract_end
    reason: Mapped[str] = mapped_column(String(500), nullable=False)

    notice_period_days_required: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    notice_period_days_served: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    shortfall_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    exit_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employee_exits.id", ondelete="SET NULL"), nullable=True
    )
    notice_buyout: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    notice_waived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    settlement_sheet_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    generated_letters_json: Mapped[list | None] = mapped_column(JSON, nullable=True)

    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="DRAFT", server_default=text("'DRAFT'")
    )  # DRAFT | CALCULATED | UNDER_REVIEW | APPROVED | FINALIZED | PAYMENT_PENDING | PARTIALLY_PAID | PAID | SETTLED | REJECTED

    gross_earnings_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    total_deductions_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    net_payable_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    paid_amount_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    payment_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="UNPAID", server_default=text("'UNPAID'")
    )  # UNPAID | PAYMENT_PENDING | PARTIALLY_PAID | PAID | FAILED
    payment_reference: Mapped[str | None] = mapped_column(String(150), nullable=True)
    payment_utr: Mapped[str | None] = mapped_column(String(150), nullable=True)
    payment_evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    payment_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    settlement_breakup: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    remarks: Mapped[str | None] = mapped_column(String(500), nullable=True)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    statement_path: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # Maker-checker (dual control) attribution: who initiated the settlement and
    # who processed it.  Neither may also approve it.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    processed_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_initiated_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    payment_initiated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_confirmed_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    payment_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    finalized_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    rejected_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    employee: Mapped["Employee"] = relationship("Employee", lazy="select")


class EmployeeYTDSalary(Base):
    """Imported employee payroll history for one April-March FY month.

    This is used only when no canonical Payslip exists for the same period, so
    migration data and newly processed payroll are never double counted.
    """

    __tablename__ = "employee_ytd_salaries"
    __table_args__ = (
        UniqueConstraint("employee_id", "period_month", "period_year", name="uq_employee_ytd_salary_period"),
        Index("ix_employee_ytd_company_fy", "company_id", "financial_year"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    employee_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False)
    company_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True)
    financial_year: Mapped[str] = mapped_column(String(9), nullable=False)
    period_month: Mapped[int] = mapped_column(Integer, nullable=False)
    period_year: Mapped[int] = mapped_column(Integer, nullable=False)
    gross_earnings_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    arrears_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    pf_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    esi_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    pt_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    lwf_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    tds_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    total_deductions_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    net_pay_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    source: Mapped[str] = mapped_column(String(30), nullable=False, default="MIGRATION", server_default=text("'MIGRATION'"))
    migration_batch_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    employee: Mapped["Employee"] = relationship("Employee", lazy="select")


class ProvisionSlip(Base):
    """Provisional payslip estimate generated before run finalization."""

    __tablename__ = "provision_slips"
    __table_args__ = (
        Index("ix_provision_slips_employee_id", "employee_id"),
        Index("ix_provision_slips_company_id", "company_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("payroll_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="CASCADE"),
        nullable=False,
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=True,
    )

    slip_number: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    period_month: Mapped[int] = mapped_column(Integer, nullable=False)
    period_year: Mapped[int] = mapped_column(Integer, nullable=False)

    gross_earnings_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    total_deductions_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    net_pay_paise: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )

    breakup: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    pdf_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="GENERATED", server_default=text("'GENERATED'")
    )
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    employee: Mapped["Employee"] = relationship("Employee", lazy="select")
    run: Mapped["PayrollRun | None"] = relationship("PayrollRun", lazy="select")


class CompanyBankAccount(Base):
    """Company operational bank account for salary disbursals and taxes."""

    __tablename__ = "company_bank_accounts"
    __table_args__ = (
        Index("ix_company_bank_accounts_company_id", "company_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    bank_name: Mapped[str] = mapped_column(String(100), nullable=False)
    account_number: Mapped[str] = mapped_column(String(50), nullable=False)
    ifsc_code: Mapped[str] = mapped_column(String(20), nullable=False)
    account_holder_name: Mapped[str] = mapped_column(String(100), nullable=False)
    account_type: Mapped[str] = mapped_column(
        String(30), nullable=False, default="CURRENT", server_default=text("'CURRENT'")
    )
    is_primary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    company: Mapped["Company"] = relationship("Company", lazy="select")


class PayrollReportExport(Base):
    """Async report exports tracker for downloading CSV/XLSX reports."""

    __tablename__ = "payroll_report_exports"
    __table_args__ = (
        Index("ix_payroll_report_exports_company_id", "company_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=True,
    )
    report_key: Mapped[str] = mapped_column(String(100), nullable=False)
    file_format: Mapped[str] = mapped_column(String(10), nullable=False, default="csv", server_default=text("'csv'"))
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    file_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )  # PENDING | PROCESSING | COMPLETED | FAILED
    filters: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ArrearLedger(Base):
    """Auditable retroactive payroll adjustment carried into an open period.

    Amounts are signed integer paise: a positive amount is an earning and a
    negative amount is a recovery.  ``target_period_id`` can be null when the
    source period is locked before the next period has been opened; the run
    service claims that pending row when the next open run is calculated.
    """

    __tablename__ = "arrear_ledgers"
    __table_args__ = (
        Index("ix_arrear_ledgers_company_employee", "company_id", "employee_id"),
        Index("ix_arrear_ledgers_target_status", "target_period_id", "status"),
        Index("ix_arrear_ledgers_source_period", "source_period_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    source_period_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payroll_periods.id", ondelete="SET NULL"), nullable=True
    )
    target_period_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payroll_periods.id", ondelete="SET NULL"), nullable=True
    )
    type: Mapped[str] = mapped_column(String(30), nullable=False)
    delta_days: Mapped[Decimal] = mapped_column(Numeric(8, 2), nullable=False, default=Decimal("0"))
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )  # PENDING | APPLIED | CANCELLED
    calculation_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    applied_run_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payroll_runs.id", ondelete="SET NULL"), nullable=True
    )
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    # Friendly aliases used by integrations which call the fields arrear_type,
    # calculation, source_id and target_id.
    arrear_type = synonym("type")
    calculation = synonym("calculation_json")
    calculation_breakdown = synonym("calculation_json")
    breakdown_json = synonym("calculation_json")
    source_id = synonym("source_period_id")
    target_id = synonym("target_period_id")

    TYPES = frozenset({"ATTENDANCE_RETRO", "LEAVE_REVERSAL", "SALARY_REVISION"})
    STATUSES = frozenset({"PENDING", "APPLIED", "CANCELLED"})


class ParallelPayrollComparisonReport(Base):
    """Persisted employee- and pay-head-level legacy payroll comparison."""

    __tablename__ = "parallel_payroll_comparison_reports"
    __table_args__ = (
        Index("ix_parallel_payroll_reports_run", "run_id"),
        Index("ix_parallel_payroll_reports_company", "company_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False
    )
    legacy_file_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    legacy_file_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="COMPLETED", server_default=text("'COMPLETED'"))
    employee_variances: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    head_variances: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    diagnoses: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    summary: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    # API/reporting aliases.
    report_json = synonym("summary")
    comparison_json = synonym("employee_variances")


class PayrollPaymentTransaction(Base):
    """Immutable payment initiation & bank reconciliation transaction ledger (P-01 / P-04).

    Supports both batch bank transfers and authorized manual bank disbursements
    without requiring an external payment gateway. Never marks a payroll run or
    payslip PAID until corresponding verified payment transactions reconcile.
    """

    __tablename__ = "payroll_payment_transactions"
    __table_args__ = (
        Index("ix_ppt_company_run", "company_id", "run_id"),
        Index("ix_ppt_company_fnf", "company_id", "fnf_id"),
        Index("ix_ppt_company_employee", "company_id", "employee_id"),
        Index("ix_ppt_company_status", "company_id", "status"),
        Index(
            "uq_ppt_company_idempotency_key",
            "company_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "uq_ppt_company_tx_ref",
            "company_id",
            "transaction_reference",
            unique=True,
            postgresql_where=text("transaction_reference IS NOT NULL AND status IN ('VERIFIED', 'PAID')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    entity_type: Mapped[str] = mapped_column(String(40), nullable=False, default="PAYROLL_RUN")  # PAYROLL_RUN | FNF_SETTLEMENT | BANK_TRANSFER
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payroll_runs.id", ondelete="SET NULL"), nullable=True
    )
    payslip_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payslips.id", ondelete="SET NULL"), nullable=True
    )
    fnf_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("full_and_final_settlements.id", ondelete="SET NULL"), nullable=True
    )
    employee_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="SET NULL"), nullable=True
    )
    payment_batch_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payment_batches.id", ondelete="SET NULL"), nullable=True
    )
    bank_account_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)

    payment_mode: Mapped[str] = mapped_column(String(30), nullable=False, default="NEFT")
    idempotency_key: Mapped[str | None] = mapped_column(String(150), nullable=True)
    expected_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    paid_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)

    transaction_reference: Mapped[str | None] = mapped_column(String(150), nullable=True)
    utr_number: Mapped[str | None] = mapped_column(String(150), nullable=True)
    evidence_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    evidence_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="PAYMENT_PENDING", server_default=text("'PAYMENT_PENDING'")
    )  # PAYMENT_PENDING | VERIFIED | PAID | PARTIALLY_PAID | FAILED | REVERSED
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    is_immutable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))

    initiated_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    initiated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reconciled_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class PayrollValidationException(Base):
    """Structured employee-wise & run-level validation exception tracking (P-11 / P-09)."""

    __tablename__ = "payroll_validation_exceptions"
    __table_args__ = (
        Index("ix_pve_company_run", "company_id", "run_id"),
        Index("ix_pve_company_severity_status", "company_id", "severity", "status"),
        Index("ix_pve_employee", "employee_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False
    )
    period_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payroll_periods.id", ondelete="SET NULL"), nullable=True
    )
    employee_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=True
    )

    code: Mapped[str] = mapped_column(String(60), nullable=False)
    severity: Mapped[str] = mapped_column(
        String(30), nullable=False, default="WARNING"
    )  # BLOCKING_ERROR | WARNING | INFORMATION
    category: Mapped[str] = mapped_column(String(50), nullable=False, default="GENERAL")
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="OPEN", server_default=text("'OPEN'")
    )  # OPEN | RESOLVED | ACKNOWLEDGED | IGNORED
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

class PayrollFinancialSource(Base):
    """Registry of exact whole sources and exit-only remaining-source postings.

    A source is immutable after registration; a conflicting version requires
    reconciliation, not an update. Salary coverage and reusable partial balance slices remain unsupported.
    """
    __tablename__ = "payroll_financial_sources"
    __table_args__ = (
        UniqueConstraint("company_id", "source_type", "source_id", name="uq_pfs_identity"),
        UniqueConstraint("id", "company_id", "employee_id", "currency", "amount_paise", name="uq_pfs_scope_amount"),
        CheckConstraint("source_type IN ('ARREAR','VARIABLE_INPUT','LEAVE_ENCASHMENT','LOAN_RECOVERY','BONUS_AWARD','REIMBURSEMENT_CLAIM')", name="pfs_type"),
        CheckConstraint("currency = 'INR'", name="pfs_currency"),
        CheckConstraint("amount_paise <> 0", name="pfs_nonzero"),
        Index("ix_pfs_employee_period", "company_id", "employee_id", "payroll_period_id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    employee_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("employees.id", ondelete="RESTRICT"), nullable=False)
    legal_entity_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("legal_entities.id", ondelete="RESTRICT"))
    payroll_period_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("payroll_periods.id", ondelete="RESTRICT"), nullable=False)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    source_version: Mapped[str] = mapped_column(String(64), nullable=False)
    source_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PayrollFinancialReservation(Base):
    """One whole source has at most one reserved/consumed owner.

    CONSUMED means posted, not paid. Released rows remain as history. A
    consumed row cannot be released by the phase-one service.
    """
    __tablename__ = "payroll_financial_reservations"
    __table_args__ = (
        ForeignKeyConstraint(["financial_source_id", "company_id", "employee_id", "currency", "reserved_amount_paise"],
                             ["payroll_financial_sources.id", "payroll_financial_sources.company_id", "payroll_financial_sources.employee_id", "payroll_financial_sources.currency", "payroll_financial_sources.amount_paise"],
                             name="fk_pfr_source_scope_amount", ondelete="RESTRICT"),
        CheckConstraint("(owner_type = 'PAYROLL_RUN' AND payroll_run_id IS NOT NULL AND fnf_settlement_id IS NULL) OR (owner_type = 'FNF_SETTLEMENT' AND payroll_run_id IS NULL AND fnf_settlement_id IS NOT NULL)", name="pfr_owner"),
        CheckConstraint("(status = 'RESERVED' AND consumed_amount_paise = 0 AND consumed_at IS NULL AND released_at IS NULL) OR (status = 'CONSUMED' AND consumed_amount_paise = reserved_amount_paise AND consumed_at IS NOT NULL AND released_at IS NULL) OR (status = 'RELEASED' AND consumed_amount_paise = 0 AND consumed_at IS NULL AND released_at IS NOT NULL AND release_reason IS NOT NULL)", name="pfr_state"),
        UniqueConstraint("company_id", "idempotency_key", name="uq_pfr_idempotency"),
        Index("uq_pfr_active_source", "financial_source_id", unique=True, postgresql_where=text("status IN ('RESERVED','CONSUMED')"), sqlite_where=text("status IN ('RESERVED','CONSUMED')")),
        Index("ix_pfr_run", "company_id", "payroll_run_id"),
        Index("ix_pfr_fnf", "company_id", "fnf_settlement_id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    financial_source_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    employee_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    owner_type: Mapped[str] = mapped_column(String(24), nullable=False)
    payroll_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("payroll_runs.id", ondelete="RESTRICT"))
    fnf_settlement_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("full_and_final_settlements.id", ondelete="RESTRICT"))
    reserved_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    consumed_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    reserved_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    release_reason: Mapped[str | None] = mapped_column(Text)


class PayrollFinancialReversal(Base):
    """Reserved schema for future reversal accounting; no reversal writer yet."""
    __tablename__ = "payroll_financial_reversals"
    __table_args__ = (
        UniqueConstraint("company_id", "idempotency_key", name="uq_pf_rev_idem"),
        CheckConstraint("reversal_amount_paise <> 0", name="pf_rev_nonzero"),
        CheckConstraint("requested_by <> approved_by", name="pf_rev_dual_actor"),
        CheckConstraint("currency = 'INR'", name="pf_rev_currency"),
    )
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    reservation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("payroll_financial_reservations.id", ondelete="RESTRICT"), nullable=False)
    reversal_amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    reversal_reason: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    requested_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    approved_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PayoutWebhookEvent(Base):
    """Legacy read-only archive table for retired PSP webhook events; retained for historical audit and migration parity."""

    __tablename__ = "payout_webhook_events"
    __table_args__ = (
        UniqueConstraint("provider", "event_id", name="uq_payout_webhook_provider_event"),
        Index("ix_payout_webhook_company_batch", "company_id", "batch_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True
    )
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payment_batches.id", ondelete="SET NULL"), nullable=True
    )
    item_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payment_batch_items.id", ondelete="SET NULL"), nullable=True
    )
    provider_payout_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    utr_number: Mapped[str | None] = mapped_column(String(120), nullable=True)
    amount_paise: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    signature_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="PROCESSED", server_default=text("'PROCESSED'"))
    processing_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CompensationReconciliationProposal(Base):
    """Explicit approval-gated workflow to reconcile legacy Gross vs CTC-inclusive packages."""

    __tablename__ = "compensation_reconciliation_proposals"
    __table_args__ = (
        Index("ix_comp_recon_company_status", "company_id", "status"),
        Index("ix_comp_recon_employee", "employee_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    compensation_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("compensations.id", ondelete="SET NULL"), nullable=True
    )

    current_stored_ctc_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    current_monthly_gross_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    current_employer_cost_annual_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    projected_total_cost_annual_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)

    proposed_ctc_annual_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    proposed_monthly_gross_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    proposed_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="CTC_INCLUSIVE")
    strategy: Mapped[str] = mapped_column(String(40), nullable=False)  # RECLASSIFY_CTC_TO_TOTAL_COST | REBALANCE_GROSS_TO_FIT_CTC
    effective_date: Mapped[date] = mapped_column(Date, nullable=False, default=date.today)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="PENDING", server_default=text("'PENDING'"))
    reason: Mapped[str] = mapped_column(String(500), nullable=False)

    created_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejected_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    applied_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    applied_compensation_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class PayrollChequePayment(Base):
    """Cheque salary disbursement record with maker-checker approval and bank-scoped cheque uniqueness."""

    __tablename__ = "payroll_cheque_payments"
    __table_args__ = (
        CheckConstraint("amount_paise > 0", name="ck_cheque_amount_positive"),
        Index(
            "uq_cheque_bank_number_active",
            "company_id",
            "company_bank_account_id",
            "cheque_number",
            unique=True,
            postgresql_where=text("status NOT IN ('CANCELLED')"),
        ),
        Index(
            "uq_cheque_idempotency",
            "company_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("ix_cheque_company_run", "company_id", "payroll_run_id"),
        Index("ix_cheque_company_emp", "company_id", "employee_id"),
        Index("ix_cheque_company_status", "company_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    payroll_run_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False
    )
    payslip_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payslips.id", ondelete="SET NULL"), nullable=True
    )
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payment_batches.id", ondelete="SET NULL"), nullable=True
    )
    batch_item_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payment_batch_items.id", ondelete="SET NULL"), nullable=True
    )
    company_bank_account_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("company_bank_accounts.id", ondelete="RESTRICT"), nullable=False
    )

    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cheque_number: Mapped[str] = mapped_column(String(60), nullable=False)
    cheque_date: Mapped[date] = mapped_column(Date, nullable=False)
    issue_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    clearance_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    payment_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)
    bounce_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    remarks: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="DRAFT", server_default=text("'DRAFT'")
    )  # DRAFT | PENDING_APPROVAL | APPROVED | ISSUED | CLEARED | BOUNCED | CANCELLED
    idempotency_key: Mapped[str | None] = mapped_column(String(150), nullable=True)

    created_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    issued_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cleared_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    bounced_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    bounced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class PayrollCashPayment(Base):
    """Cash voucher salary disbursement with acknowledgment, receipt attachment & configurable compliance warnings."""

    __tablename__ = "payroll_cash_payments"
    __table_args__ = (
        CheckConstraint("amount_paise > 0", name="ck_cash_amount_positive"),
        UniqueConstraint("company_id", "cash_voucher_number", name="uq_cash_company_voucher"),
        Index(
            "uq_cash_idempotency",
            "company_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("ix_cash_company_run", "company_id", "payroll_run_id"),
        Index("ix_cash_company_emp", "company_id", "employee_id"),
        Index("ix_cash_company_status", "company_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    payroll_run_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False
    )
    payslip_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payslips.id", ondelete="SET NULL"), nullable=True
    )
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payment_batches.id", ondelete="SET NULL"), nullable=True
    )
    batch_item_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("payment_batch_items.id", ondelete="SET NULL"), nullable=True
    )

    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cash_voucher_number: Mapped[str] = mapped_column(String(80), nullable=False)
    payment_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    paid_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    received_by: Mapped[str | None] = mapped_column(String(150), nullable=True)
    receipt_attachment: Mapped[str | None] = mapped_column(String(500), nullable=True)
    employee_acknowledgment: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acknowledged_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reconciled_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    compliance_warnings: Mapped[list | None] = mapped_column(JSON, nullable=True)
    remarks: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="DRAFT", server_default=text("'DRAFT'")
    )  # DRAFT | PENDING_APPROVAL | APPROVED | PAID | ACKNOWLEDGED | RECONCILED | CANCELLED
    idempotency_key: Mapped[str | None] = mapped_column(String(150), nullable=True)

    created_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
