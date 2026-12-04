"""Holiday calendar database model."""

from __future__ import annotations

from datetime import date, datetime
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class HolidayCalendar(Base):
    """Company holidays list with tenant, branch/regional/department scope, optional flag, and archival support."""

    __tablename__ = "holiday_calendar"
    __table_args__ = (
        CheckConstraint("branch IS NULL OR length(trim(branch)) > 0", name="ck_holiday_branch_nonempty"),
        Index(
            "uq_holiday_company_wide_active",
            "company_id",
            "holiday_date",
            unique=True,
            postgresql_where=text(
                "branch_id IS NULL AND branch IS NULL AND country IS NULL "
                "AND state IS NULL AND department IS NULL AND is_archived = false"
            ),
            sqlite_where=text(
                "branch_id IS NULL AND branch IS NULL AND country IS NULL "
                "AND state IS NULL AND department IS NULL AND is_archived = 0"
            ),
        ),
        Index(
            "uq_holiday_branch_id_active",
            "company_id",
            "holiday_date",
            "branch_id",
            unique=True,
            postgresql_where=text("branch_id IS NOT NULL AND department IS NULL AND is_archived = false"),
            sqlite_where=text("branch_id IS NOT NULL AND department IS NULL AND is_archived = 0"),
        ),
        Index(
            "uq_holiday_branch_name_active",
            "company_id",
            "holiday_date",
            "branch",
            unique=True,
            postgresql_where=text(
                "branch IS NOT NULL AND branch_id IS NULL AND department IS NULL AND is_archived = false"
            ),
            sqlite_where=text(
                "branch IS NOT NULL AND branch_id IS NULL AND department IS NULL AND is_archived = 0"
            ),
        ),
        Index(
            "uq_holiday_country_active",
            "company_id",
            "holiday_date",
            "country",
            unique=True,
            postgresql_where=text(
                "country IS NOT NULL AND state IS NULL AND branch_id IS NULL "
                "AND branch IS NULL AND department IS NULL AND is_archived = false"
            ),
            sqlite_where=text(
                "country IS NOT NULL AND state IS NULL AND branch_id IS NULL "
                "AND branch IS NULL AND department IS NULL AND is_archived = 0"
            ),
        ),
        Index(
            "uq_holiday_state_active",
            "company_id",
            "holiday_date",
            "state",
            unique=True,
            postgresql_where=text(
                "state IS NOT NULL AND branch_id IS NULL AND branch IS NULL "
                "AND department IS NULL AND is_archived = false"
            ),
            sqlite_where=text(
                "state IS NOT NULL AND branch_id IS NULL AND branch IS NULL "
                "AND department IS NULL AND is_archived = 0"
            ),
        ),
        Index(
            "uq_holiday_department_active",
            "company_id",
            "holiday_date",
            "department",
            unique=True,
            postgresql_where=text(
                "department IS NOT NULL AND branch_id IS NULL AND branch IS NULL "
                "AND state IS NULL AND is_archived = false"
            ),
            sqlite_where=text(
                "department IS NOT NULL AND branch_id IS NULL AND branch IS NULL "
                "AND state IS NULL AND is_archived = 0"
            ),
        ),
        Index("ix_holiday_company_date", "company_id", "holiday_date"),
        Index("ix_holiday_company_id", "company_id"),
        Index("ix_holiday_company_branch_id", "company_id", "branch_id"),
        Index("ix_holiday_company_archived", "company_id", "is_archived"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    holiday_name: Mapped[str] = mapped_column(String(150), nullable=False)
    holiday_date: Mapped[date] = mapped_column(Date, nullable=False)
    holiday_type: Mapped[str] = mapped_column(String(50), nullable=False)  # NATIONAL, REGIONAL, COMPANY_HOLIDAY, OPTIONAL
    branch_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("branches.id", ondelete="SET NULL"),
        nullable=True,
    )
    branch: Mapped[str | None] = mapped_column(String(100), nullable=True)
    country: Mapped[str | None] = mapped_column(String(100), nullable=True)
    state: Mapped[str | None] = mapped_column(String(100), nullable=True)
    department: Mapped[str | None] = mapped_column(String(100), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_recurring: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_optional: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    is_archived: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class EmployeeOptionalHolidaySelection(Base):
    """Employee selection and approval workflow record for optional/restricted holidays."""

    __tablename__ = "employee_optional_holiday_selections"
    __table_args__ = (
        UniqueConstraint("company_id", "employee_id", "holiday_id", name="uq_opt_holiday_emp_holiday"),
        CheckConstraint(
            "status IN ('PENDING', 'APPROVED', 'REJECTED', 'CANCELLED')",
            name="status_valid",
        ),
        Index("ix_opt_holiday_company_emp_year", "company_id", "employee_id", "holiday_year"),
        Index("ix_opt_holiday_company_status", "company_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    holiday_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("holiday_calendar.id", ondelete="CASCADE", name="fk_emp_opt_holiday_sel_holiday_id"),
        nullable=False,
    )
    holiday_year: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING", server_default=text("'PENDING'"))
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    selected_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
