"""Full-featured Service and Repository for Payroll Cycle Management."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll import PayCycle, PayrollCycleLog


class PayCycleFullService:
    @staticmethod
    async def list_cycles(
        db: AsyncSession,
        status_filter: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> List[PayCycle]:
        """Fetch all payroll cycles for the organization ordered by period."""
        stmt = select(PayCycle)
        if company_id is not None:
            stmt = stmt.where(PayCycle.company_id == company_id)
        if status_filter:
            stmt = stmt.where(PayCycle.status == status_filter.upper())
        stmt = stmt.order_by(PayCycle.period_year.desc(), PayCycle.period_month.desc(), PayCycle.created_at.desc())

        res = await db.execute(stmt)
        return list(res.scalars().all())

    @staticmethod
    async def get_cycle_by_id(
        db: AsyncSession, cycle_id: uuid.UUID, company_id: Optional[uuid.UUID] = None
    ) -> Optional[PayCycle]:
        """Get single cycle by ID scoped to organization."""
        stmt = select(PayCycle).where(PayCycle.id == cycle_id)
        if company_id is not None:
            stmt = stmt.where(PayCycle.company_id == company_id)
        res = await db.execute(stmt)
        return res.scalars().first()

    @staticmethod
    async def create_cycle(
        db: AsyncSession,
        data: Dict[str, Any],
        actor_email: Optional[str] = None,
        ip_address: Optional[str] = None,
        browser: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayCycle:
        """Create new payroll cycle and log audit trail."""
        p_month = int(data.get("period_month", 1))
        p_year = int(data.get("period_year", date.today().year))
        eff_cid = company_id or (uuid.UUID(str(data["company_id"])) if data.get("company_id") else None)

        # Check for duplicate cycle in same period for tenant
        existing_stmt = select(PayCycle).where(
            PayCycle.period_month == p_month,
            PayCycle.period_year == p_year,
        )
        if eff_cid is not None:
            existing_stmt = existing_stmt.where(PayCycle.company_id == eff_cid)
        res = await db.execute(existing_stmt)
        if res.scalars().first():
            from app.core.exceptions import ConflictException
            raise ConflictException(message=f"A payroll cycle for {p_month}/{p_year} already exists.")

        # Convert date strings if needed
        def parse_d(val):
            if isinstance(val, str) and val.strip():
                return date.fromisoformat(val.strip())
            return val if isinstance(val, date) else None

        new_cycle = PayCycle(
            company_id=eff_cid,
            name=data.get("name", f"Payroll Cycle {p_month:02d}/{p_year}"),
            frequency=data.get("frequency", "MONTHLY"),
            period_month=p_month,
            period_year=p_year,
            status="DRAFT",
            start_date=parse_d(data.get("start_date")),
            end_date=parse_d(data.get("end_date")),
            processing_date=parse_d(data.get("processing_date")),
            payment_date=parse_d(data.get("payment_date")),
            payslip_generation_date=parse_d(data.get("payslip_generation_date")),
            attendance_lock_date=parse_d(data.get("attendance_lock_date")),
            leave_lock_date=parse_d(data.get("leave_lock_date")),
            overtime_lock_date=parse_d(data.get("overtime_lock_date")),
            locks=data.get("locks") or {
                "attendance": False, "leaves": False, "overtime": False,
                "components": False, "tax": False, "payslips": False
            },
            automation=data.get("automation") or {
                "auto_generation": True, "auto_payslip": True, "auto_calc": True,
                "auto_email": True, "auto_whatsapp": False, "auto_rollover": True
            },
            remarks=data.get("remarks", "")
        )

        db.add(new_cycle)
        await db.flush()

        # Write cycle log
        log_entry = PayrollCycleLog(
            cycle_id=new_cycle.id,
            action="CREATED",
            actor=actor_email or "System Admin",
            previous_value=None,
            updated_value=new_cycle.status,
            ip_address=ip_address or "127.0.0.1",
            browser=browser or "Dashboard Web",
            reason="Created new payroll cycle"
        )
        db.add(log_entry)

        await db.commit()
        await db.refresh(new_cycle)
        return new_cycle

    @staticmethod
    async def update_cycle(
        db: AsyncSession,
        cycle_id: uuid.UUID,
        payload: Dict[str, Any],
        actor_email: Optional[str] = None,
        ip_address: Optional[str] = None,
        browser: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> Optional[PayCycle]:
        """Update cycle details with audit logging and immutability checks."""
        from app.services.payroll.state_machine import PayCycleStateMachine

        cycle = await PayCycleFullService.get_cycle_by_id(db, cycle_id, company_id=company_id)
        if not cycle:
            return None
        PayCycleStateMachine.assert_mutable(cycle.status, is_locked=bool(cycle.is_locked))

        def parse_d(val):
            if isinstance(val, str) and val.strip():
                return date.fromisoformat(val.strip())
            return val if isinstance(val, date) else val

        for field, val in payload.items():
            if hasattr(cycle, field) and val is not None:
                if field.endswith("_date"):
                    setattr(cycle, field, parse_d(val))
                else:
                    setattr(cycle, field, val)

        cycle.updated_at = datetime.utcnow()
        db.add(cycle)

        # Write log
        log_entry = PayrollCycleLog(
            cycle_id=cycle.id,
            action="UPDATED",
            actor=actor_email or "System Admin",
            previous_value="Previous config",
            updated_value="Updated config",
            ip_address=ip_address or "127.0.0.1",
            browser=browser or "Dashboard Web",
            reason=payload.get("reason", "Updated payroll cycle settings")
        )
        db.add(log_entry)

        await db.commit()
        await db.refresh(cycle)
        return cycle

    @staticmethod
    async def activate_cycle(
        db: AsyncSession,
        cycle_id: uuid.UUID,
        actor_email: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> Optional[PayCycle]:
        """Mark target cycle as sole Active cycle for this tenant."""
        cycle = await PayCycleFullService.get_cycle_by_id(db, cycle_id, company_id=company_id)
        if not cycle:
            return None
        deact = update(PayCycle).values(is_active=False)
        if cycle.company_id is not None:
            deact = deact.where(PayCycle.company_id == cycle.company_id)
        await db.execute(deact)

        cycle.is_active = True
        if str(cycle.status or "").upper() == "DRAFT":
            cycle.status = "DRAFT"
        cycle.updated_at = datetime.utcnow()
        db.add(cycle)

        log_entry = PayrollCycleLog(
            cycle_id=cycle.id,
            action="ACTIVATED",
            actor=actor_email or "System Admin",
            previous_value="INACTIVE",
            updated_value="ACTIVE (RUNNING)",
            reason="Activated payroll cycle as primary active run"
        )
        db.add(log_entry)

        await db.commit()
        await db.refresh(cycle)
        return cycle

    @staticmethod
    async def toggle_lock(
        db: AsyncSession,
        cycle_id: uuid.UUID,
        lock_state: bool,
        locks_data: Optional[Dict[str, bool]] = None,
        actor_email: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> Optional[PayCycle]:
        """Lock or unlock approved payroll cycle granular flags."""
        from app.services.payroll.state_machine import PayCycleStateMachine

        cycle = await PayCycleFullService.get_cycle_by_id(db, cycle_id, company_id=company_id)
        if not cycle:
            return None
        if str(cycle.status or "").upper() in {"PAID", "DISBURSED", "CLOSED", "PAYMENT_PENDING", "PARTIALLY_PAID"}:
            raise ValueError(f"Cannot modify lock state on a '{cycle.status}' cycle.")
        if lock_state and str(cycle.status or "").upper() != "LOCKED":
            PayCycleStateMachine.assert_transition(cycle.status, "LOCKED", context="toggle_lock")
            cycle.status = "LOCKED"
            cycle.locked_at = datetime.utcnow()
        elif not lock_state and str(cycle.status or "").upper() == "LOCKED":
            cycle.status = "APPROVED"

        cycle.is_locked = lock_state

        if locks_data:
            current_locks = cycle.locks or {}
            current_locks.update(locks_data)
            cycle.locks = current_locks

        cycle.updated_at = datetime.utcnow()
        db.add(cycle)

        log_entry = PayrollCycleLog(
            cycle_id=cycle.id,
            action="LOCKED" if lock_state else "UNLOCKED",
            actor=actor_email or "System Admin",
            previous_value=str(not lock_state),
            updated_value=str(lock_state),
            reason=f"Cycle {'locked' if lock_state else 'unlocked'} by authorized role"
        )
        db.add(log_entry)

        await db.commit()
        await db.refresh(cycle)
        return cycle

    @staticmethod
    async def duplicate_cycle(db: AsyncSession, cycle_id: uuid.UUID, actor_email: Optional[str] = None) -> Optional[PayCycle]:
        """Duplicate an existing payroll cycle for future period."""
        existing = await PayCycleFullService.get_cycle_by_id(db, cycle_id)
        if not existing:
            return None

        next_month = (existing.period_month % 12) + 1
        next_year = existing.period_year + (1 if existing.period_month == 12 else 0)

        new_cycle = PayCycle(
            name=f"{existing.name} (Copy)",
            frequency=existing.frequency,
            period_month=next_month,
            period_year=next_year,
            status="DRAFT",
            start_date=existing.start_date,
            end_date=existing.end_date,
            processing_date=existing.processing_date,
            payment_date=existing.payment_date,
            is_active=False,
            is_locked=False,
            locks={
                "attendance": False, "leaves": False, "overtime": False,
                "components": False, "tax": False, "payslips": False
            },
            automation=existing.automation or {},
            remarks=f"Duplicated from {existing.name}"
        )

        db.add(new_cycle)
        await db.commit()
        await db.refresh(new_cycle)
        return new_cycle

    @staticmethod
    async def archive_cycle(db: AsyncSession, cycle_id: uuid.UUID, actor_email: Optional[str] = None) -> Optional[PayCycle]:
        """Archive a completed or old cycle."""
        cycle = await PayCycleFullService.get_cycle_by_id(db, cycle_id)
        if not cycle:
            return None

        cycle.status = "ARCHIVED"
        cycle.is_active = False
        cycle.updated_at = datetime.utcnow()
        db.add(cycle)

        await db.commit()
        await db.refresh(cycle)
        return cycle

    @staticmethod
    async def delete_cycle(
        db: AsyncSession, cycle_id: uuid.UUID, company_id: Optional[uuid.UUID] = None
    ) -> bool:
        """Delete draft or cancelled cycle."""
        from app.services.payroll.state_machine import PayCycleStateMachine

        cycle = await PayCycleFullService.get_cycle_by_id(db, cycle_id, company_id=company_id)
        if not cycle:
            return False
        PayCycleStateMachine.assert_mutable(cycle.status, is_locked=bool(cycle.is_locked))

        await db.delete(cycle)
        await db.commit()
        return True

    @staticmethod
    async def get_logs(db: AsyncSession) -> List[Dict[str, Any]]:
        """Retrieve audit logs for payroll cycles."""
        stmt = select(PayrollCycleLog).order_by(PayrollCycleLog.created_at.desc()).limit(100)
        res = await db.execute(stmt)
        logs = res.scalars().all()
        return [
            {
                "id": str(l.id),
                "cycle_id": str(l.cycle_id) if l.cycle_id else None,
                "action": l.action,
                "actor": l.actor or "System Admin",
                "previous_value": l.previous_value or "None",
                "updated_value": l.updated_value or "Updated",
                "ip_address": l.ip_address or "127.0.0.1",
                "browser": l.browser or "Dashboard Web",
                "reason": l.reason or "Payroll cycle operation",
                "timestamp": l.created_at.isoformat() if l.created_at else ""
            }
            for l in logs
        ]
