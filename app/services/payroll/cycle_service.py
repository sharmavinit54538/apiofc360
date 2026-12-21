"""Service for Payroll Periods management (canonical period entity).

Replaces PayCycle - all operations now on PayrollPeriod.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime
from typing import Any, Optional
from fastapi import HTTPException, status
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll import PayrollRun, PayrollAuditLog
from app.models.payroll_models import PayrollPeriod
from app.services.payroll.audit_service import PayrollAuditService
from app.services.payroll.attendance_to_payroll_sync_service import AttendanceToPayrollSyncService

logger = logging.getLogger(__name__)


class PayrollCycleService:
    """Business logic for Payroll Periods (canonical)."""

    @classmethod
    async def get_cycle(
        cls, session: AsyncSession, cycle_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollPeriod:
        stmt = select(PayrollPeriod).where(PayrollPeriod.id == cycle_id)
        if company_id is not None:
            stmt = stmt.where(PayrollPeriod.company_id == company_id)
        cycle = (await session.execute(stmt)).scalar_one_or_none()
        if not cycle:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Payroll period '{cycle_id}' not found.",
            )
        return cycle

    @classmethod
    async def list_cycles(
        cls,
        session: AsyncSession,
        company_id: Optional[uuid.UUID] = None,
        status_filter: Optional[str] = None,
        year: Optional[int] = None,
        month: Optional[int] = None,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        stmt = select(PayrollPeriod)
        if company_id is not None:
            stmt = stmt.where(PayrollPeriod.company_id == company_id)
        if status_filter:
            stmt = stmt.where(func.upper(PayrollPeriod.status) == status_filter.upper())
        if year is not None:
            stmt = stmt.where(PayrollPeriod.period_year == year)
        if month is not None:
            stmt = stmt.where(PayrollPeriod.period_month == month)
        if search:
            stmt = stmt.where(PayrollPeriod.name.ilike(f"%{search}%"))
        stmt = stmt.order_by(desc(PayrollPeriod.period_year), desc(PayrollPeriod.period_month))

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await session.execute(count_stmt)).scalar() or 0

        offset = max(0, (page - 1) * page_size)
        stmt = stmt.offset(offset).limit(page_size)
        items = list((await session.execute(stmt)).scalars().all())

        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    @classmethod
    async def create_cycle(
        cls,
        session: AsyncSession,
        company_id: uuid.UUID,
        name: str,
        frequency: str,
        period_month: int,
        period_year: int,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        processing_date: Optional[date] = None,
        payment_date: Optional[date] = None,
        regularisation_deadline: Optional[datetime] = None,
        remarks: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> PayrollPeriod:
        # Check for duplicate period for same company/period
        existing = await session.execute(
            select(PayrollPeriod).where(
                PayrollPeriod.company_id == company_id,
                PayrollPeriod.period_month == period_month,
                PayrollPeriod.period_year == period_year,
            )
        )
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Payroll period for {period_month}/{period_year} already exists.",
            )

        if start_date and end_date:
            if end_date < start_date:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="end_date must be on or after start_date.",
                )
            overlap_q = select(PayrollPeriod).where(
                PayrollPeriod.company_id == company_id,
                PayrollPeriod.status != "VOID",
                PayrollPeriod.start_date.isnot(None),
                PayrollPeriod.end_date.isnot(None),
                PayrollPeriod.start_date <= end_date,
                PayrollPeriod.end_date >= start_date,
            ).limit(1)
            overlap_row = (await session.execute(overlap_q)).scalar_one_or_none()
            if overlap_row is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Date range overlaps with existing payroll period '{overlap_row.name}' ({overlap_row.start_date} to {overlap_row.end_date}).",
                )

        # Defaults: processing_date = end_date, payment_date = pay_date
        processing_date = processing_date or end_date
        payment_date = payment_date or end_date
        pay_date = payment_date

        cycle = PayrollPeriod(
            id=uuid.uuid4(),
            company_id=company_id,
            name=name,
            start_date=start_date,
            end_date=end_date,
            pay_date=pay_date,
            processing_date=processing_date,
            payment_date=payment_date,
            period_month=period_month,
            period_year=period_year,
            status="OPEN",
            is_locked=False,
            regularisation_deadline=regularisation_deadline,
            remarks=remarks.strip() if isinstance(remarks, str) and remarks.strip() else None,
        )
        session.add(cycle)

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollPeriod",
            entity_id=cycle.id,
            action="CREATE",
            company_id=company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=None,
            after_status="OPEN",
            reason="Payroll period created",
        )
        await session.commit()
        await session.refresh(cycle)
        return cycle

    @classmethod
    async def _assert_no_immutable_runs(
        cls,
        session: AsyncSession,
        cycle_id: uuid.UUID,
        *,
        detail: str,
    ) -> None:
        from app.models.payroll import Payslip

        immutable_run = (
            await session.execute(
                select(PayrollRun.id)
                .where(
                    PayrollRun.period_id == cycle_id,
                    (
                        PayrollRun.is_locked.is_(True)
                        | PayrollRun.status.in_(
                            ("APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID")
                        )
                    ),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        paid_slip = (
            await session.execute(
                select(Payslip.id)
                .join(PayrollRun, PayrollRun.id == Payslip.payroll_run_id)
                .where(PayrollRun.period_id == cycle_id, Payslip.payment_status == "PAID")
                .limit(1)
            )
        ).scalar_one_or_none()
        if immutable_run is not None or paid_slip is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

    @classmethod
    async def reopen_cycle(
        cls,
        session: AsyncSession,
        cycle_id: uuid.UUID,
        reason: str,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollPeriod:
        cycle = await cls.get_cycle(session, cycle_id, company_id=company_id)
        
        # Status guard: can only reopen from LOCKED, CLOSED, PROCESSING
        if cycle.status not in ("LOCKED", "CLOSED", "PROCESSING"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Period in '{cycle.status}' state cannot be reopened.",
            )

        await cls._assert_no_immutable_runs(
            session,
            cycle_id,
            detail="Cannot reopen payroll period with approved, finalized, locked, or paid payroll runs.",
        )

        old_status = cycle.status
        cycle.status = "OPEN"
        cycle.is_locked = False
        cycle.locked_by = None
        cycle.locked_at = None
        cycle.attendance_locked_at = None
        cycle.attendance_locked_by = None
        cycle.unlock_reason = reason
        cycle.remarks = reason

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollPeriod",
            entity_id=cycle.id,
            action="REOPEN",
            company_id=cycle.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="OPEN",
            reason=reason,
        )
        await session.commit()
        await session.refresh(cycle)
        return cycle

    @classmethod
    async def lock_cycle(
        cls,
        session: AsyncSession,
        cycle_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
        reason: Optional[str] = None,
    ) -> PayrollPeriod:
        cycle = await cls.get_cycle(session, cycle_id, company_id=company_id)
        
        # Status guard: can only lock from OPEN
        if cycle.status != "OPEN":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Period in '{cycle.status}' state cannot be locked.",
            )

        old_status = cycle.status
        cycle.status = "LOCKED"
        cycle.is_locked = True
        cycle.locked_by = user_id
        cycle.locked_at = datetime.now()
        cycle.attendance_locked_at = cycle.attendance_locked_at or cycle.locked_at
        cycle.attendance_locked_by = cycle.attendance_locked_by or user_id
        cycle.unlock_reason = None
        clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else None
        if clean_reason:
            cycle.remarks = clean_reason

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollPeriod",
            entity_id=cycle.id,
            action="LOCK",
            company_id=cycle.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="LOCKED",
            reason=clean_reason or "Payroll period locked",
        )
        await AttendanceToPayrollSyncService.sync_on_attendance_lock(session, cycle, commit=False)
        await session.commit()
        await session.refresh(cycle)
        return cycle

    @classmethod
    async def lock_attendance(
        cls,
        session: AsyncSession,
        cycle_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollPeriod:
        cycle = await cls.get_cycle(session, cycle_id, company_id=company_id)
        if cycle.attendance_locked_at is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Attendance is already locked for this period.")
        now = datetime.now()
        cycle.attendance_locked_at = now
        cycle.attendance_locked_by = user_id
        cycle.unlock_reason = None
        await PayrollAuditService.log_event(
            session=session, entity_type="PayrollPeriod", entity_id=cycle.id,
            action="ATTENDANCE_LOCK", company_id=cycle.company_id, actor_id=user_id,
            actor_role=user_role, before_status=cycle.status, after_status=cycle.status,
            reason="Attendance locked for payroll",
        )
        sync_result = await AttendanceToPayrollSyncService.sync_on_attendance_lock(session, cycle, commit=False)
        cycle.remarks = f"Attendance locked; {sync_result['variable_input_count']} variable inputs synchronised"
        await session.commit()
        await session.refresh(cycle)
        return cycle

    @classmethod
    async def unlock_attendance(
        cls,
        session: AsyncSession,
        cycle_id: uuid.UUID,
        reason: str,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollPeriod:
        if not reason or not reason.strip():
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="An unlock reason is required.")
        cycle = await cls.get_cycle(session, cycle_id, company_id=company_id)
        if cycle.attendance_locked_at is None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Attendance is not locked for this period.")
        if cycle.is_locked or cycle.status in ("LOCKED", "CLOSED"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot unlock attendance while payroll period is '{cycle.status}'.",
            )
        await cls._assert_no_immutable_runs(
            session,
            cycle_id,
            detail="Cannot unlock attendance for a period with approved, finalized, locked, or paid payroll runs.",
        )
        cycle.attendance_locked_at = None
        cycle.attendance_locked_by = None
        cycle.unlock_reason = reason.strip()
        await PayrollAuditService.log_event(
            session=session, entity_type="PayrollPeriod", entity_id=cycle.id,
            action="ATTENDANCE_UNLOCK", company_id=cycle.company_id, actor_id=user_id,
            actor_role=user_role, before_status="ATTENDANCE_LOCKED", after_status="ATTENDANCE_OPEN",
            reason=cycle.unlock_reason, extra_data={"unlock_reason": cycle.unlock_reason},
        )
        await session.commit()
        await session.refresh(cycle)
        return cycle

    @classmethod
    async def void_cycle(
        cls,
        session: AsyncSession,
        cycle_id: uuid.UUID,
        reason: str,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollPeriod:
        cycle = await cls.get_cycle(session, cycle_id, company_id=company_id)
        
        # Check if non-cancelled runs exist
        runs_stmt = select(PayrollRun).where(
            PayrollRun.period_id == cycle_id,
            PayrollRun.status.notin_(["CANCELLED", "VOID", "REJECTED"])
        )
        existing_runs = (await session.execute(runs_stmt)).scalars().all()
        if existing_runs:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot void period with active payroll runs. Cancel or delete runs first.",
            )

        old_status = cycle.status
        cycle.status = "VOID"
        cycle.remarks = reason

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollPeriod",
            entity_id=cycle.id,
            action="VOID",
            company_id=cycle.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="VOID",
            reason=reason,
        )
        await session.commit()
        await session.refresh(cycle)
        return cycle

    @classmethod
    async def get_active_cycle(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
    ) -> Optional[PayrollPeriod]:
        stmt = (
            select(PayrollPeriod)
            .where(
                PayrollPeriod.company_id == company_id,
                PayrollPeriod.status.in_(("OPEN", "LOCKED", "PROCESSING")),
            )
            .order_by(desc(PayrollPeriod.period_year), desc(PayrollPeriod.period_month), desc(PayrollPeriod.created_at))
            .limit(1)
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    @classmethod
    async def update_cycle(
        cls,
        session: AsyncSession,
        cycle_id: uuid.UUID,
        updates: dict[str, Any],
        *,
        company_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> PayrollPeriod:
        cycle = await cls.get_cycle(session, cycle_id, company_id=company_id)
        if cycle.is_locked or str(cycle.status or "").upper() in ("CLOSED", "VOID", "LOCKED"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Payroll period in '{cycle.status}' state cannot be updated.",
            )
        await cls._assert_no_immutable_runs(
            session,
            cycle_id,
            detail="Payroll period with approved, finalized, locked, or paid runs cannot be modified.",
        )
        new_start = updates.get("start_date") or cycle.start_date
        new_end = updates.get("end_date") or cycle.end_date
        if new_start and new_end:
            if new_end < new_start:
                raise HTTPException(status_code=422, detail="end_date must be on or after start_date.")
            overlap = (
                await session.execute(
                    select(PayrollPeriod)
                    .where(
                        PayrollPeriod.company_id == company_id,
                        PayrollPeriod.id != cycle_id,
                        PayrollPeriod.status != "VOID",
                        PayrollPeriod.start_date.isnot(None),
                        PayrollPeriod.end_date.isnot(None),
                        PayrollPeriod.start_date <= new_end,
                        PayrollPeriod.end_date >= new_start,
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if overlap is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Date range overlaps with existing payroll period '{overlap.name}'.",
                )
        for field in ("name", "start_date", "end_date", "processing_date", "payment_date", "pay_date", "regularisation_deadline", "remarks"):
            if field in updates and updates[field] is not None:
                setattr(cycle, field, updates[field])
        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollPeriod",
            entity_id=cycle.id,
            action="UPDATE",
            company_id=cycle.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=cycle.status,
            after_status=cycle.status,
            reason=str(updates.get("remarks") or "Payroll period updated"),
        )
        await session.commit()
        await session.refresh(cycle)
        return cycle

    @classmethod
    async def close_cycle(
        cls,
        session: AsyncSession,
        cycle_id: uuid.UUID,
        *,
        company_id: uuid.UUID,
        reason: str = "Period closed",
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> PayrollPeriod:
        cycle = await cls.get_cycle(session, cycle_id, company_id=company_id)
        if str(cycle.status or "").upper() in ("CLOSED", "VOID"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Payroll period is already '{cycle.status}'.",
            )
        open_runs = (
            await session.execute(
                select(PayrollRun.id)
                .where(
                    PayrollRun.period_id == cycle_id,
                    PayrollRun.status.in_(("DRAFT", "PROCESSING", "PROCESSED", "CALCULATED", "UNDER_REVIEW", "PENDING_APPROVAL")),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if open_runs is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot close payroll period while in-progress or pending payroll runs remain.",
            )
        old_status = cycle.status
        cycle.status = "CLOSED"
        cycle.is_locked = True
        cycle.locked_by = cycle.locked_by or user_id
        cycle.locked_at = cycle.locked_at or datetime.now()
        cycle.remarks = reason
        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollPeriod",
            entity_id=cycle.id,
            action="CLOSE",
            company_id=cycle.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="CLOSED",
            reason=reason,
        )
        await session.commit()
        await session.refresh(cycle)
        return cycle

    @classmethod
    async def delete_cycle(
        cls,
        session: AsyncSession,
        cycle_id: uuid.UUID,
        *,
        company_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> dict[str, str]:
        from app.models.payroll_models import VariableInput
        cycle = await cls.get_cycle(session, cycle_id, company_id=company_id)
        if cycle.is_locked or str(cycle.status or "").upper() == "CLOSED":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Closed or locked payroll periods cannot be deleted.")
        has_runs = (
            await session.execute(select(PayrollRun.id).where(PayrollRun.period_id == cycle_id).limit(1))
        ).scalar_one_or_none()
        has_vars = (
            await session.execute(
                select(VariableInput.id)
                .where(VariableInput.period_id == cycle_id, VariableInput.is_locked == True)  # noqa: E712
                .limit(1)
            )
        ).scalar_one_or_none()
        if has_runs is not None or has_vars is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot delete payroll period that has linked payroll runs or locked financial inputs.",
            )
        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollPeriod",
            entity_id=cycle.id,
            action="DELETE",
            company_id=cycle.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=cycle.status,
            after_status="DELETED",
            reason="Deleted unused payroll period",
        )
        await session.delete(cycle)
        await session.commit()
        return {"id": str(cycle_id), "status": "DELETED"}

    @classmethod
    async def get_logs(cls, session: AsyncSession, limit: int = 100) -> list[dict]:
        stmt = select(PayrollAuditLog).where(
            PayrollAuditLog.entity_type == "PayrollPeriod"
        ).order_by(desc(PayrollAuditLog.created_at)).limit(limit)
        res = await session.execute(stmt)
        logs = res.scalars().all()
        return [
            {
                "id": str(l.id),
                "cycle_id": str(l.entity_id) if l.entity_id else None,
                "action": l.action,
                "actor": l.actor_role or "System Admin",
                "previous_value": l.old_status or "None",
                "updated_value": l.new_status or "Updated",
                "ip_address": l.extra_data.get("ip", "127.0.0.1") if l.extra_data else "127.0.0.1",
                "browser": l.extra_data.get("browser", "Dashboard Web") if l.extra_data else "Dashboard Web",
                "reason": l.reason or "Payroll period operation",
                "timestamp": l.created_at.isoformat() if l.created_at else ""
            }
            for l in logs
        ]
