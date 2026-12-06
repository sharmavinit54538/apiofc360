"""Retroactive attendance/leave/salary adjustments and arrear carry-forward."""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.payroll import SalaryStructure
from app.models.payroll_models import ArrearLedger, Compensation, PayrollPeriod
from app.services.payroll.money import as_decimal, round_paise


class ArrearService:
    TYPES = frozenset({"ATTENDANCE_RETRO", "LEAVE_REVERSAL", "SALARY_REVISION"})
    STATUSES = frozenset({"PENDING", "APPLIED", "CANCELLED"})

    @staticmethod
    def _require_company(company_id: Optional[uuid.UUID]) -> uuid.UUID:
        if not isinstance(company_id, uuid.UUID):
            raise HTTPException(status_code=403, detail="A valid payroll tenant is required.")
        return company_id

    @staticmethod
    def _integer_paise(value: Any) -> int:
        # bool is an int subclass; do not accept it as money.
        if type(value) is not int or not -(2**63) <= value < 2**63:
            raise HTTPException(status_code=422, detail="Arrear amounts must be signed integer paise within bigint range.")
        return value

    @classmethod
    async def _period(cls, session: AsyncSession, period_id: uuid.UUID, company_id: uuid.UUID) -> PayrollPeriod:
        row = await session.get(PayrollPeriod, period_id)
        if row is None or row.company_id != company_id:
            raise HTTPException(status_code=404, detail="Payroll period not found for this tenant.")
        return row

    @classmethod
    async def next_open_period(
        cls,
        session: AsyncSession,
        *,
        company_id: Optional[uuid.UUID],
        source_period_id: Optional[uuid.UUID],
        legal_entity_id: Optional[uuid.UUID] = None,
    ) -> Optional[PayrollPeriod]:
        company_id = cls._require_company(company_id)
        source = await cls._period(session, source_period_id, company_id) if source_period_id else None
        if source is not None:
            if legal_entity_id is not None and source.legal_entity_id != legal_entity_id:
                raise HTTPException(status_code=409, detail="Cross-entity arrear requires payroll reconciliation.")
            legal_entity_id = source.legal_entity_id
        stmt = select(PayrollPeriod).where(
            PayrollPeriod.company_id == company_id,
            PayrollPeriod.legal_entity_id == legal_entity_id,
            PayrollPeriod.status == "OPEN",
            PayrollPeriod.is_locked.is_(False),
        )
        if source is not None:
            stmt = stmt.where(
                (PayrollPeriod.period_year > source.period_year)
                | ((PayrollPeriod.period_year == source.period_year)
                   & (PayrollPeriod.period_month > source.period_month))
            )
        stmt = stmt.order_by(PayrollPeriod.period_year, PayrollPeriod.period_month, PayrollPeriod.id).limit(1)
        return (await session.execute(stmt)).scalars().first()

    @classmethod
    async def daily_rate_paise(cls, session: AsyncSession, employee_id: uuid.UUID, *, company_id: Optional[uuid.UUID] = None) -> int:
        """Use monthly gross / 30 for retroactive day adjustments."""
        employee = await session.get(Employee, employee_id)
        if employee is None or employee.is_deleted or (company_id is not None and employee.company_id != company_id):
            raise HTTPException(status_code=404, detail="Employee not found for this tenant.")
        company_id = cls._require_company(employee.company_id)
        today = date.today()
        comp = (await session.execute(
            select(Compensation).where(
                Compensation.employee_id == employee_id,
                Compensation.company_id == company_id,
                Compensation.status == "ACTIVE",
                Compensation.effective_date <= today,
                or_(Compensation.effective_to.is_(None), Compensation.effective_to >= today),
            ).order_by(Compensation.effective_date.desc(), Compensation.version_number.desc(), Compensation.id).limit(1)
        )).scalars().first()
        if comp is not None:
            if comp.currency != "INR":
                raise HTTPException(status_code=409, detail="Non-INR arrear requires explicit currency reconciliation.")
            monthly = int(comp.basic_monthly_paise or 0) + int(comp.hra_monthly_paise or 0) + int(comp.special_allowance_monthly_paise or 0)
            if monthly:
                return round_paise(Decimal(monthly) / Decimal("30"))
        salary = (await session.execute(
            select(SalaryStructure).where(
                SalaryStructure.employee_id == employee_id,
                SalaryStructure.company_id == company_id,
                SalaryStructure.is_active.is_(True),
                SalaryStructure.effective_from <= today,
                or_(SalaryStructure.effective_to.is_(None), SalaryStructure.effective_to >= today),
            ).order_by(SalaryStructure.effective_from.desc(), SalaryStructure.created_at.desc(), SalaryStructure.id).limit(1)
        )).scalars().first()
        if salary is not None:
            if salary.currency != "INR":
                raise HTTPException(status_code=409, detail="Non-INR arrear requires explicit currency reconciliation.")
            monthly = sum(as_decimal(getattr(salary, f, 0)) for f in (
                "basic_monthly", "hra_monthly", "special_allowance_monthly", "conveyance_monthly"
            )) * 100
            return round_paise(monthly / Decimal("30"))
        raise HTTPException(status_code=409, detail="No valid salary rate available for arrear calculation.")

    @classmethod
    async def create_arrear(
        cls,
        session: AsyncSession,
        *,
        employee_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
        source_period_id: Optional[uuid.UUID] = None,
        target_period_id: Optional[uuid.UUID] = None,
        arrear_type: str = "ATTENDANCE_RETRO",
        delta_days: Any = Decimal("0"),
        amount_paise: Optional[int] = None,
        calculation_json: Optional[dict[str, Any]] = None,
        created_by: Optional[uuid.UUID] = None,
        daily_rate_paise: Optional[int] = None,
        source_id: Optional[uuid.UUID] = None,
        target_id: Optional[uuid.UUID] = None,
        type: Optional[str] = None,
    ) -> ArrearLedger:
        """Create a pending signed-paise arrear and assign its next open period."""
        if source_period_id is not None and source_id is not None and source_period_id != source_id:
            raise HTTPException(status_code=422, detail="Conflicting source period identifiers.")
        if target_period_id is not None and target_id is not None and target_period_id != target_id:
            raise HTTPException(status_code=422, detail="Conflicting target period identifiers.")
        source_period_id = source_period_id or source_id
        target_period_id = target_period_id or target_id
        arrear_type = str(type or arrear_type).strip().upper()
        if arrear_type not in cls.TYPES:
            raise HTTPException(status_code=422, detail=f"Unsupported arrear type '{arrear_type}'.")
        employee = await session.get(Employee, employee_id)
        if employee is None or employee.is_deleted or (company_id is not None and employee.company_id != company_id):
            raise HTTPException(status_code=404, detail="Employee not found for this tenant.")
        company_id = cls._require_company(employee.company_id)
        source = await cls._period(session, source_period_id, company_id) if source_period_id else None
        if source is not None and source.legal_entity_id != employee.legal_entity_id:
            raise HTTPException(status_code=409, detail="Cross-entity arrear requires payroll reconciliation.")
        try:
            days = as_decimal(delta_days)
            if abs(days) > Decimal("999999.99") or days != days.quantize(Decimal("0.01")):
                raise ValueError("Delta days must fit numeric(8,2).")
        except (ValueError, InvalidOperation, TypeError) as exc:
            raise HTTPException(status_code=422, detail="Invalid arrear delta days.") from exc
        rate = daily_rate_paise
        if rate is not None and cls._integer_paise(rate) < 0:
            raise HTTPException(status_code=422, detail="Daily rate cannot be negative.")
        if amount_paise is None:
            if rate is None:
                rate = await cls.daily_rate_paise(session, employee_id, company_id=company_id)
            if cls._integer_paise(rate) < 0:
                raise HTTPException(status_code=409, detail="Calculated daily rate cannot be negative.")
            amount_paise = round_paise(Decimal(rate) * days)
        amount_paise = cls._integer_paise(amount_paise)
        if target_period_id is None:
            target = await cls.next_open_period(session, company_id=company_id,
                source_period_id=source_period_id, legal_entity_id=employee.legal_entity_id)
            target_period_id = target.id if target else None
        else:
            target = await cls._period(session, target_period_id, company_id)
        if target is not None:
            if target.legal_entity_id != employee.legal_entity_id:
                raise HTTPException(status_code=409, detail="Target period belongs to a different legal entity.")
            if target.status != "OPEN" or target.is_locked:
                raise HTTPException(status_code=409, detail="Target payroll period is not open.")
            if source is not None and (target.period_year, target.period_month) <= (source.period_year, source.period_month):
                raise HTTPException(status_code=422, detail="Target period must follow the source period.")
        details = dict(calculation_json or {})
        details.update(delta_days=str(days), daily_rate_paise=rate, amount_paise=amount_paise)
        row = ArrearLedger(
            id=uuid.uuid4(),
            company_id=company_id,
            employee_id=employee_id,
            source_period_id=source_period_id,
            target_period_id=target_period_id,
            type=arrear_type,
            delta_days=days,
            amount_paise=amount_paise,
            status="PENDING",
            calculation_json=details,
            created_by=created_by,
        )
        session.add(row)
        await session.flush()
        return row

    @classmethod
    async def create_retroactive_arrear(cls, session: AsyncSession, **kwargs) -> ArrearLedger:
        return await cls.create_arrear(session, **kwargs)

    @classmethod
    async def pending_for_run(cls, session: AsyncSession, run, *, claim: bool = False) -> list[ArrearLedger]:
        """Read candidates without changing them; lock rows only during processing.

        The caller must keep the transaction open through mark_applied and commit
        the employee postings and ledger updates together. No SKIP LOCKED: a
        competing calculation must not silently omit a financial source.
        """
        company_id = cls._require_company(run.company_id)
        if not run.period_id:
            return []
        period = await cls._period(session, run.period_id, company_id)
        if period.legal_entity_id != run.legal_entity_id or (period.period_year, period.period_month) != (run.period_year, run.period_month):
            raise HTTPException(status_code=409, detail="Payroll run and period scope mismatch.")
        if claim and run.status != "PROCESSING":
            raise HTTPException(status_code=409, detail="Arrears may only be claimed by a processing run.")
        stmt = (select(ArrearLedger).join(Employee, Employee.id == ArrearLedger.employee_id)
            .where(ArrearLedger.company_id == company_id,
                   Employee.company_id == company_id,
                   Employee.legal_entity_id == run.legal_entity_id,
                   Employee.is_deleted.is_(False),
                   ArrearLedger.status == "PENDING",
                   or_(ArrearLedger.target_period_id == run.period_id, ArrearLedger.target_period_id.is_(None)))
            .order_by(ArrearLedger.id))
        if claim:
            stmt = stmt.with_for_update(of=ArrearLedger).execution_options(populate_existing=True)
        rows = list((await session.execute(stmt)).scalars().all())
        eligible = []
        sources = {}
        for row in rows:
            if row.applied_run_id is not None or row.applied_at is not None:
                raise HTTPException(status_code=409, detail="Pending arrear contains an existing application record.")
            if row.source_period_id is not None:
                if row.source_period_id not in sources:
                    sources[row.source_period_id] = await cls._period(session, row.source_period_id, company_id)
                source = sources[row.source_period_id]
                if source.legal_entity_id != period.legal_entity_id:
                    raise HTTPException(status_code=409, detail="Cross-entity arrear requires payroll reconciliation.")
                if (source.period_year, source.period_month) >= (run.period_year, run.period_month):
                    if row.target_period_id is not None:
                        raise HTTPException(status_code=409, detail="Arrear targets its source period or an earlier period.")
                    continue
            eligible.append(row)
        return eligible

    @classmethod
    def mark_applied(cls, rows: list[ArrearLedger], run_id: uuid.UUID, *, target_period_id: Optional[uuid.UUID] = None) -> None:
        """Apply locked, consumed rows only; validate all rows before mutation."""
        if not isinstance(run_id, uuid.UUID):
            raise HTTPException(status_code=422, detail="A valid payroll run ID is required.")
        seen = set()
        for row in rows:
            if row.id in seen:
                raise HTTPException(status_code=409, detail="Duplicate arrear in payroll calculation.")
            seen.add(row.id)
            if row.status != "PENDING" or row.applied_run_id is not None or row.applied_at is not None:
                raise HTTPException(status_code=409, detail="Arrear is no longer pending; recalculate payroll.")
            cls._integer_paise(row.amount_paise)
            if target_period_id is not None and row.target_period_id not in (None, target_period_id):
                raise HTTPException(status_code=409, detail="Arrear is assigned to another payroll period.")
            if row.target_period_id is None and target_period_id is None:
                raise HTTPException(status_code=409, detail="Arrear application requires a target payroll period.")
        now = datetime.now(timezone.utc)
        for row in rows:
            if target_period_id is not None:
                row.target_period_id = target_period_id
            row.status = "APPLIED"
            row.applied_run_id = run_id
            row.applied_at = now

    @classmethod
    async def cancel(cls, session: AsyncSession, arrear_id: uuid.UUID, reason: str = "Cancelled", *, company_id: Optional[uuid.UUID] = None) -> ArrearLedger:
        company_id = cls._require_company(company_id)
        stmt = select(ArrearLedger).where(ArrearLedger.id == arrear_id,
            ArrearLedger.company_id == company_id).with_for_update().execution_options(populate_existing=True)
        row = (await session.execute(stmt)).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Arrear entry not found.")
        if row.status != "PENDING" or row.applied_run_id is not None or row.applied_at is not None:
            raise HTTPException(status_code=409, detail="Only unapplied pending arrears can be cancelled.")
        from app.services.payroll.financial_reconciliation_service import FinancialReconciliationService
        await FinancialReconciliationService.assert_source_unowned(
            session, company_id=company_id, employee_id=row.employee_id,
            source_type="ARREAR", source_id=row.id,
        )
        row.status = "CANCELLED"
        row.calculation_json = {**(row.calculation_json or {}), "cancellation_reason": reason}
        await session.flush()
        return row


# Domain-friendly alias for callers that use the longer service name.
ArrearLedgerService = ArrearService
