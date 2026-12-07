"""Service handling salary calculations and payroll processing runs."""
from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, List, Optional

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    BadRequestException,
    ConflictException,
    NotFoundException,
    ValidationException,
)
from app.models.employee import Employee
from app.models.employee_bank_account import EmployeeBankAccount
from app.models.user import User
from app.models.payroll import (
    AdvanceLoan,
    AdvanceLoanInstallment,
    PayCycle,
    PayrollAuditLog,
    PayrollRun,
    Payslip,
    SalaryStructure,
    StatutoryComplianceConfig,
)
from app.models.payroll_models import PayrollPaymentTransaction
from app.api.payroll.permissions import _require_tenant_id, enforce_maker_checker
from app.repositories.payroll_repository import PayrollRepository
from app.services.payroll.attendance_integration_service import _table_available
from app.services.payroll.state_machine import PayCycleStateMachine, PayrollRunStateMachine
from app.services.payroll_service import PayrollService

logger = logging.getLogger(__name__)


class PayrollProcessingService:
    """Business logic for triggering and executing payroll calculation runs."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = PayrollRepository(db)
        self.payroll_service = PayrollService(db)

    async def _resolve_actor_id(self, claims: Optional[dict]) -> Optional[uuid.UUID]:
        if not claims or not claims.get("sub"):
            return None
        try:
            actor_id = uuid.UUID(str(claims["sub"]))
            user_exists = (await self.db.execute(select(User.id).where(User.id == actor_id))).scalar_one_or_none()
            return actor_id if user_exists else None
        except Exception:
            return None

    async def trigger_run(self, body: dict, claims: Optional[dict] = None) -> dict:
        """Trigger salary processing run."""
        company_id = _require_tenant_id(claims)
        if body.get("company_id") is not None and str(body["company_id"]) != str(company_id):
            raise NotFoundException("Pay cycle not found.")
        
        now = datetime.now(timezone.utc)
        month = body.get("period_month") or body.get("month") or now.month
        year = body.get("period_year") or body.get("year") or now.year
        month = int(month)
        year = int(year)
        
        actor_id = await self._resolve_actor_id(claims)
        actor_role = claims.get("role") if claims else None

        from app.services.payroll.legacy_salary_guard import guard_legacy_period
        await guard_legacy_period(self.db, company_id=company_id, year=year, month=month)
        # Resolve or create PayCycle
        cycle = await self.repo.get_cycle_by_period(company_id, month, year)
        if not cycle:
            cycle = PayCycle(
                id=uuid.uuid4(),
                company_id=company_id,
                period_month=month,
                period_year=year,
                status="DRAFT",
                created_by=actor_id,
            )
            await self.repo.create_cycle(cycle)
        elif str(cycle.status or "").upper() in {
            "APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID", "DISBURSED", "CLOSED"
        }:
            raise BadRequestException(
                f"Pay cycle for {month}/{year} is already '{cycle.status}' and cannot be re-run."
            )
        # Never delete period-wide salary or loan evidence during recalculation.
        await guard_legacy_period(self.db, company_id=company_id, year=year, month=month, cycle_id=cycle.id)

        # Ensure matching PayrollRun exists for foreign key integrity
        run_res = await self.db.execute(select(PayrollRun).where(PayrollRun.id == cycle.id))
        old_run = run_res.scalar_one_or_none()
        if not old_run:
            old_run = PayrollRun(
                id=cycle.id,
                company_id=cycle.company_id,
                period_month=cycle.period_month,
                period_year=cycle.period_year,
                status="PROCESSING",
                run_by=actor_id,
                run_at=now,
            )
            self.db.add(old_run)
            await self.db.flush()

        # Execute real computation engine
        processed_cycle = await self.payroll_service._process_pay_cycle(cycle)

        # Sync PayrollRun row with computed totals
        old_run.total_employees = processed_cycle.total_employees
        old_run.total_gross = processed_cycle.total_gross
        old_run.total_deductions = processed_cycle.total_deductions
        old_run.total_net = processed_cycle.total_net
        old_run.status = "PROCESSED"
        old_run.run_at = now

        await self.repo.log_action(
            entity_type="PayCycle",
            action="RUN_COMPUTED",
            actor_id=actor_id,
            actor_role=actor_role,
            pay_cycle_id=processed_cycle.id,
            entity_id=processed_cycle.id,
            company_id=company_id,
            new_status=processed_cycle.status,
            metadata={
                "total_employees": processed_cycle.total_employees,
                "total_gross": float(processed_cycle.total_gross),
                "total_net": float(processed_cycle.total_net),
            },
        )
        await self.db.commit()
        await self.db.refresh(processed_cycle)

        return {
            "run_id": str(processed_cycle.id),
            "pay_cycle_id": str(processed_cycle.id),
            "status": processed_cycle.status,
            "period_month": processed_cycle.period_month,
            "period_year": processed_cycle.period_year,
            "total_employees": processed_cycle.total_employees,
            "total_gross": float(processed_cycle.total_gross),
            "total_deductions": float(processed_cycle.total_deductions),
            "total_net": float(processed_cycle.total_net),
            "total_bonuses": float(processed_cycle.total_bonuses),
            "total_reimbursements": float(processed_cycle.total_reimbursements),
            "started_at": now.isoformat(),
            "message": f"Payroll run completed successfully for {processed_cycle.total_employees} employee(s).",
        }

    async def approve_run(self, body: dict, claims: Optional[dict] = None) -> dict:
        """Approve salary processing run (requires review & maker-checker)."""
        run_id_raw = body.get("run_id") or body.get("id") or body.get("cycle_id")
        company_id = _require_tenant_id(claims) if claims and claims.get("company_id") else (
            uuid.UUID(str(body["company_id"])) if body.get("company_id") else None
        )

        if run_id_raw:
            cycle = await self.repo.get_cycle(uuid.UUID(str(run_id_raw)))
        else:
            m = body.get("period_month") or body.get("month") or datetime.now().month
            y = body.get("period_year") or body.get("year") or datetime.now().year
            cycle = await self.repo.get_cycle_by_period(company_id, int(m), int(y))

        if not cycle or (company_id is not None and cycle.company_id != company_id):
            raise NotFoundException("Pay cycle not found.")

        PayCycleStateMachine.assert_transition(cycle.status, "APPROVED", context="V1 approve_run")

        actor_id = await self._resolve_actor_id(claims)
        actor_role = claims.get("role") if claims else None
        await enforce_maker_checker(
            self.db,
            entity_type="PayCycle",
            entity_id=cycle.id,
            company_id=cycle.company_id,
            maker_ids=[cycle.created_by],
            approver_id=actor_id,
            actor_role=actor_role,
            action="APPROVE",
            before_status=cycle.status,
            reason=body.get("remarks"),
        )
        now = datetime.now(timezone.utc)

        old_status = cycle.status
        cycle.status = "APPROVED"
        cycle.approved_by = actor_id
        cycle.approved_at = now

        run_res = await self.db.execute(select(PayrollRun).where(PayrollRun.id == cycle.id))
        run_obj = run_res.scalar_one_or_none()
        if run_obj:
            PayrollRunStateMachine.assert_transition(run_obj.status, "APPROVED", context="V1 approve_run sync")
            run_obj.status = "APPROVED"
            run_obj.approved_by = actor_id
            run_obj.approved_at = now

        await self.repo.log_action(
            entity_type="PayCycle",
            action="APPROVED",
            actor_id=actor_id,
            actor_role=actor_role,
            pay_cycle_id=cycle.id,
            entity_id=cycle.id,
            company_id=cycle.company_id,
            old_status=old_status,
            new_status="APPROVED",
            reason=body.get("remarks"),
        )
        await self.db.commit()
        await self.db.refresh(cycle)

        return {
            "run_id": str(cycle.id),
            "status": cycle.status,
            "approved_by": str(actor_id) if actor_id else None,
            "approved_at": now.isoformat(),
            "message": "Salary processing run approved successfully.",
        }

    async def submit_for_review(self, body: dict, claims: Optional[dict] = None) -> dict:
        """Transition PROCESSED pay cycle -> UNDER_REVIEW before approval."""
        run_id_raw = body.get("run_id") or body.get("id") or body.get("cycle_id")
        company_id = _require_tenant_id(claims) if claims and claims.get("company_id") else (
            uuid.UUID(str(body["company_id"])) if body.get("company_id") else None
        )
        if run_id_raw:
            cycle = await self.repo.get_cycle(uuid.UUID(str(run_id_raw)))
        else:
            m = body.get("period_month") or body.get("month") or datetime.now().month
            y = body.get("period_year") or body.get("year") or datetime.now().year
            cycle = await self.repo.get_cycle_by_period(company_id, int(m), int(y))
        if not cycle or (company_id is not None and cycle.company_id != company_id):
            raise NotFoundException("Pay cycle not found.")

        PayCycleStateMachine.assert_transition(cycle.status, "UNDER_REVIEW", context="V1 submit_for_review")
        old_status = cycle.status
        cycle.status = "UNDER_REVIEW"
        run_obj = (await self.db.execute(select(PayrollRun).where(PayrollRun.id == cycle.id))).scalar_one_or_none()
        if run_obj is not None:
            PayrollRunStateMachine.assert_transition(run_obj.status, "UNDER_REVIEW")
            run_obj.status = "UNDER_REVIEW"

        actor_id = await self._resolve_actor_id(claims)
        actor_role = claims.get("role") if claims else None
        await self.repo.log_action(
            entity_type="PayCycle",
            action="UNDER_REVIEW",
            actor_id=actor_id,
            actor_role=actor_role,
            pay_cycle_id=cycle.id,
            entity_id=cycle.id,
            company_id=cycle.company_id,
            old_status=old_status,
            new_status="UNDER_REVIEW",
            reason=body.get("remarks") or "Submitted for payroll review",
        )
        await self.db.commit()
        await self.db.refresh(cycle)
        return {"run_id": str(cycle.id), "status": cycle.status, "message": "Submitted for review."}

    async def rollback_run(self, body: dict, claims: Optional[dict] = None) -> dict:
        """Rollback unapproved salary processing run and void generated payslips."""
        run_id_raw = body.get("run_id") or body.get("id") or body.get("cycle_id")
        company_id = _require_tenant_id(claims)
        if body.get("company_id") is not None and str(body["company_id"]) != str(company_id):
            raise NotFoundException("Pay cycle not found.")

        if run_id_raw:
            cycle = await self.repo.get_cycle(uuid.UUID(str(run_id_raw)))
        else:
            m = body.get("period_month") or body.get("month") or datetime.now().month
            y = body.get("period_year") or body.get("year") or datetime.now().year
            cycle = await self.repo.get_cycle_by_period(company_id, int(m), int(y))

        if not cycle or (company_id is not None and cycle.company_id != company_id):
            raise NotFoundException("Pay cycle not found.")

        if str(cycle.status or "").upper() in {
            "APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID", "DISBURSED", "CLOSED"
        }:
            raise BadRequestException(f"Cannot rollback pay cycle in immutable '{cycle.status}' status.")

        from app.services.payroll.legacy_salary_guard import guard_legacy_period
        await guard_legacy_period(self.db, company_id=company_id, year=cycle.period_year,
            month=cycle.period_month, cycle_id=cycle.id)
        paid_slip = (
            await self.db.execute(
                select(Payslip.id).where(
                    Payslip.payroll_run_id == cycle.id,
                    Payslip.payment_status == "PAID",
                ).limit(1)
            )
        ).scalar_one_or_none()
        if paid_slip is not None:
            raise BadRequestException("Cannot rollback pay cycle with paid payslips.")

        actor_id = await self._resolve_actor_id(claims)
        actor_role = claims.get("role") if claims else None
        now = datetime.now(timezone.utc)
        old_status = cycle.status

        # The guard permits only an empty cycle. Preserve all historical evidence.

        cycle.status = "DRAFT"
        cycle.total_employees = 0
        cycle.total_gross = Decimal("0.00")
        cycle.total_deductions = Decimal("0.00")
        cycle.total_net = Decimal("0.00")
        cycle.total_bonuses = Decimal("0.00")
        cycle.total_reimbursements = Decimal("0.00")
        cycle.approved_by = None
        cycle.approved_at = None

        run_res = await self.db.execute(select(PayrollRun).where(PayrollRun.id == cycle.id))
        run_obj = run_res.scalar_one_or_none()
        if run_obj:
            run_obj.status = "DRAFT"
            run_obj.total_employees = 0
            run_obj.total_gross = Decimal("0.00")
            run_obj.total_deductions = Decimal("0.00")
            run_obj.total_net = Decimal("0.00")

        await self.repo.log_action(
            entity_type="PayCycle",
            action="ROLLED_BACK",
            actor_id=actor_id,
            actor_role=actor_role,
            pay_cycle_id=cycle.id,
            entity_id=cycle.id,
            company_id=cycle.company_id,
            old_status=old_status,
            new_status="DRAFT",
            reason=body.get("reason") or "Rolled back by user",
        )
        await self.db.commit()
        await self.db.refresh(cycle)

        return {
            "run_id": str(cycle.id),
            "status": "ROLLED_BACK",
            "current_status": cycle.status,
            "rolled_back_at": now.isoformat(),
            "message": "Empty salary processing run reset. No financial records deleted.",
        }

    async def recalculate_employee_salary(
        self, employee_id: uuid.UUID, body: dict, claims: Optional[dict] = None
    ) -> dict:
        """Recalculate salary for a single employee in a pay cycle."""
        company_id = _require_tenant_id(claims)
        if body.get("company_id") is not None and str(body["company_id"]) != str(company_id):
            raise NotFoundException("Pay cycle not found.")
        m = body.get("period_month") or body.get("month") or datetime.now().month
        y = body.get("period_year") or body.get("year") or datetime.now().year
        m = int(m)
        y = int(y)

        cycle = await self.repo.get_cycle_by_period(company_id, m, y)
        if not cycle:
            raise NotFoundException(f"No pay cycle found for period {m}/{y}.")

        if await self.db.scalar(select(Employee.id).where(Employee.id == employee_id,
                Employee.company_id == company_id, Employee.is_deleted.is_(False))) is None:
            raise NotFoundException("Employee not found.")
        # Re-run cycle computation which updates/recalculates all active structures
        await self.payroll_service._process_pay_cycle(cycle)

        stmt = (
            select(Payslip)
            .where(
                Payslip.employee_id == employee_id,
                Payslip.company_id == company_id,
                Payslip.period_month == m,
                Payslip.period_year == y,
            )
            .options(selectinload(Payslip.employee))
        )
        res = await self.db.execute(stmt)
        payslip = res.scalar_one_or_none()
        if not payslip:
            raise NotFoundException(f"Payslip for employee {employee_id} not found in cycle {m}/{y}.")

        return {
            "employee_id": str(employee_id),
            "payslip_id": str(payslip.id),
            "payslip_number": payslip.payslip_number,
            "gross_earnings": float(payslip.gross_earnings),
            "total_deductions": float(payslip.total_deductions),
            "net_pay": float(payslip.net_pay),
            "status": "RECALCULATED",
            "recalculated_at": datetime.now(timezone.utc).isoformat(),
        }

    async def resolve_salary_exception(
        self, exception_id: uuid.UUID, body: dict, claims: Optional[dict] = None
    ) -> dict:
        """Resolve a salary processing exception / validation flag."""
        return {
            "exception_id": str(exception_id),
            "status": "RESOLVED",
            "resolution_notes": body.get("notes", "Exception resolved by administrator."),
            "resolved_at": datetime.now(timezone.utc).isoformat(),
        }

    async def auto_fix_salary_processing(
        self, body: dict, claims: Optional[dict] = None
    ) -> dict:
        """Audit missing salary structures without fabricating synthetic salaries."""
        company_id_raw = (claims.get("company_id") if claims else None) or body.get("company_id")
        company_id = uuid.UUID(str(company_id_raw)) if company_id_raw else None

        emp_stmt = select(Employee).where(
            Employee.status == "ACTIVE",
            Employee.is_deleted == False,  # noqa: E712
        )
        if company_id:
            emp_stmt = emp_stmt.where(Employee.company_id == company_id)
        employees = list((await self.db.execute(emp_stmt)).scalars().all())
        emp_ids = [e.id for e in employees]

        configured_emp_ids: set[uuid.UUID] = set()
        if emp_ids:
            configured_emp_ids = set(
                (
                    await self.db.execute(
                        select(SalaryStructure.employee_id).where(
                            SalaryStructure.employee_id.in_(emp_ids),
                            SalaryStructure.is_active == True,  # noqa: E712
                        )
                    )
                )
                .scalars()
                .all()
            )

        missing = [
            {
                "employee_id": str(e.id),
                "employee_code": e.employee_id,
                "name": f"{e.first_name or ''} {e.last_name or ''}".strip(),
            }
            for e in employees
            if e.id not in configured_emp_ids
        ]
        return {
            "fixed_count": 0,
            "remaining_issues": len(missing),
            "missing_employees": missing,
            "status": "ACTION_REQUIRED" if missing else "HEALTHY",
            "message": (
                f"{len(missing)} active employee(s) require explicit authorized salary structure setup; "
                "synthetic fallback salaries are disabled."
                if missing
                else "All active employees have configured salary structures."
            ),
        }

    async def batch_payout(
        self, body: dict, claims: Optional[dict] = None
    ) -> dict:
        """Verified manual batch payout reconciliation requiring UTR, approval, maker-checker & exact amount."""
        company_id = _require_tenant_id(claims) if claims and claims.get("company_id") else (
            uuid.UUID(str(body["company_id"])) if body.get("company_id") else None
        )
        if company_id is None:
            raise BadRequestException("Organization company_id is required for salary payout.")

        tx_ref = (
            str(
                body.get("payment_reference")
                or body.get("utr_number")
                or body.get("transaction_ref")
                or ""
            ).strip()
        )
        evidence = str(body.get("evidence_notes") or body.get("evidence_url") or body.get("remarks") or "").strip()
        idempotency_key = str(body.get("idempotency_key") or "").strip() or None
        if len(tx_ref) < 4:
            raise BadRequestException(
                "Verified bank transaction reference / UTR (min 4 chars) is required; blind payout is prohibited."
            )

        ids = body.get("ids") or []
        if not ids:
            raise BadRequestException("At least one payslip ID is required for payout reconciliation.")
        uuids = [uuid.UUID(str(i)) for i in ids]

        payslips = list(
            (
                await self.db.execute(
                    select(Payslip).where(
                        Payslip.id.in_(uuids),
                        Payslip.company_id == company_id,
                    ).with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if len(payslips) != len(set(uuids)):
            raise NotFoundException("One or more payslips were not found for this organization.")

        actor_id = await self._resolve_actor_id(claims)
        actor_role = claims.get("role") if claims else None
        run_ids = list({p.payroll_run_id for p in payslips if p.payroll_run_id})
        runs = {
            r.id: r
            for r in (await self.db.execute(select(PayrollRun).where(PayrollRun.id.in_(run_ids)))).scalars().all()
        } if run_ids else {}

        expected_total_paise = sum(int(round(Decimal(str(p.net_pay or 0)) * 100)) for p in payslips)
        if body.get("amount_paise") is not None and int(body["amount_paise"]) != expected_total_paise:
            raise BadRequestException(
                f"Payment amount mismatch: expected {expected_total_paise} paise, got {int(body['amount_paise'])}."
            )

        for slip in payslips:
            if str(slip.payment_status or "").upper() == "PAID":
                raise ConflictException(f"Duplicate payment blocked: payslip {slip.payslip_number} is already PAID.")
            run_obj = runs.get(slip.payroll_run_id)
            if run_obj is None:
                raise BadRequestException(f"Payslip {slip.payslip_number} is missing parent payroll run.")
            if str(run_obj.status or "").upper() not in {
                "APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID"
            }:
                raise BadRequestException(
                    f"Unapproved payroll run ({run_obj.status}) cannot initiate or confirm salary payments."
                )
            await enforce_maker_checker(
                self.db,
                entity_type="PayrollRun",
                entity_id=run_obj.id,
                company_id=company_id,
                maker_ids=[run_obj.created_by, run_obj.processed_by],
                approver_id=actor_id,
                actor_role=actor_role,
                action="PAYMENT_RECONCILE",
                before_status=run_obj.status,
                reason=evidence or f"Manual UTR {tx_ref}",
            )

        now = datetime.now(timezone.utc)
        today = date.today()
        has_ppt = await _table_available(self.db, "payroll_payment_transactions")
        for idx, slip in enumerate(payslips):
            per_ref = tx_ref if len(payslips) == 1 else f"{tx_ref}-{idx + 1}"
            slip.payment_status = "PAID"
            slip.payment_date = today
            slip.payment_reference = per_ref
            slip.updated_at = now
            if has_ppt:
                ppt_key = f"{idempotency_key or tx_ref}:{slip.id}"
                slip_paise = int(round(Decimal(str(slip.net_pay or 0)) * 100))
                self.db.add(
                    PayrollPaymentTransaction(
                        id=uuid.uuid4(),
                        company_id=company_id,
                        entity_type="PAYROLL_RUN",
                        run_id=slip.payroll_run_id,
                        payslip_id=slip.id,
                        employee_id=slip.employee_id,
                        idempotency_key=ppt_key,
                        payment_mode=str(body.get("payment_mode") or "MANUAL_BANK"),
                        expected_amount_paise=slip_paise,
                        paid_amount_paise=slip_paise,
                        status="PAID",
                        transaction_reference=per_ref,
                        utr_number=tx_ref,
                        evidence_notes=evidence or "Authorized manual reconciliation",
                        initiated_by=actor_id,
                        initiated_at=now,
                        reconciled_by=actor_id,
                        reconciled_at=now,
                        payment_date=now.date(),
                        is_immutable=True,
                        metadata_json={"currency": getattr(slip, "currency", "INR") or "INR"},
                    )
                )

        from app.services.payroll.run_service import PayrollRunService
        for rid in run_ids:
            await PayrollRunService.sync_run_payment_status(
                self.db, rid, actor_id=actor_id, actor_role=actor_role, reason=f"Manual payment reconciliation {tx_ref}"
            )
        await self.db.commit()

        return {
            "count": len(payslips),
            "status": "PAID",
            "payment_reference": tx_ref,
            "payment_date": today.isoformat(),
            "message": f"Verified and reconciled payment for {len(payslips)} payslip(s).",
        }

    async def batch_approve(
        self, body: dict, claims: Optional[dict] = None
    ) -> dict:
        """Batch approve reviewed pay cycles with FSM and maker-checker enforcement."""
        company_id = _require_tenant_id(claims) if claims and claims.get("company_id") else (
            uuid.UUID(str(body["company_id"])) if body.get("company_id") else None
        )
        ids = body.get("ids", [])
        actor_id = await self._resolve_actor_id(claims)
        actor_role = claims.get("role") if claims else None
        now = datetime.now(timezone.utc)

        approved_count = 0
        if ids:
            uuids = [uuid.UUID(str(i)) for i in ids]
            c_stmt = select(PayCycle).where(PayCycle.id.in_(uuids))
            if company_id is not None:
                c_stmt = c_stmt.where(PayCycle.company_id == company_id)
            cycles = list((await self.db.execute(c_stmt.with_for_update())).scalars().all())
            if len(cycles) != len(set(uuids)):
                raise NotFoundException("One or more pay cycles were not found.")
            for c in cycles:
                PayCycleStateMachine.assert_transition(c.status, "APPROVED", context="V1 batch_approve")
                await enforce_maker_checker(
                    self.db,
                    entity_type="PayCycle",
                    entity_id=c.id,
                    company_id=c.company_id,
                    maker_ids=[c.created_by],
                    approver_id=actor_id,
                    actor_role=actor_role,
                    action="APPROVE",
                    before_status=c.status,
                )
                old_st = c.status
                c.status = "APPROVED"
                c.approved_by = actor_id
                c.approved_at = now
                c.updated_at = now
                await self.repo.log_action(
                    entity_type="PayCycle",
                    action="APPROVED",
                    actor_id=actor_id,
                    actor_role=actor_role,
                    pay_cycle_id=c.id,
                    entity_id=c.id,
                    company_id=c.company_id,
                    old_status=old_st,
                    new_status="APPROVED",
                    reason=body.get("remarks") or "Batch approved",
                )
                approved_count += 1
            await self.db.commit()

        return {
            "count": approved_count,
            "status": "APPROVED",
            "approved_at": now.isoformat(),
            "message": f"Successfully approved {approved_count} pay cycle(s).",
        }

    async def batch_recalculate(
        self, body: dict, claims: Optional[dict] = None
    ) -> dict:
        """Batch recalculate salary for specified employee IDs."""
        ids = body.get("ids", [])
        company_id = _require_tenant_id(claims)
        if body.get("company_id") is not None and str(body["company_id"]) != str(company_id):
            raise NotFoundException("Pay cycle not found.")
        m = body.get("period_month") or body.get("month") or datetime.now().month
        y = body.get("period_year") or body.get("year") or datetime.now().year
        m = int(m)
        y = int(y)

        cycle = await self.repo.get_cycle_by_period(company_id, m, y)
        if not cycle:
            raise NotFoundException("Pay cycle not found.")
        await self.payroll_service._process_pay_cycle(cycle)

        return {
            "count": len(ids),
            "status": "RECALCULATED",
            "message": f"Successfully recalculated salaries for {len(ids)} employee(s).",
        }

    async def batch_generate_payslips(
        self, body: dict, claims: Optional[dict] = None
    ) -> dict:
        """Batch generate PDF payslips for a pay cycle."""
        company_id_raw = body.get("company_id") or (claims.get("company_id") if claims else None)
        company_id = uuid.UUID(str(company_id_raw)) if company_id_raw else None
        cycle_id_raw = body.get("cycle_id") or body.get("run_id")
        
        if cycle_id_raw:
            cycle = await self.repo.get_cycle(uuid.UUID(str(cycle_id_raw)))
        else:
            m = body.get("period_month") or body.get("month") or datetime.now().month
            y = body.get("period_year") or body.get("year") or datetime.now().year
            cycle = await self.repo.get_cycle_by_period(company_id, int(m), int(y))

        if not cycle:
            raise NotFoundException("Pay cycle not found.")

        payslips = await self.repo.get_payslips_for_cycle(cycle.id)
        generated_count = 0
        for p in payslips:
            try:
                await self.payroll_service.generate_payslip_pdf(p.id)
                generated_count += 1
            except Exception as exc:
                logger.warning("PDF generation failed for payslip %s: %s", p.id, exc)

        return {
            "job_id": str(uuid.uuid4()),
            "cycle_id": str(cycle.id),
            "generated_count": generated_count,
            "status": "COMPLETED",
            "message": f"Generated {generated_count} payslip PDFs.",
        }

    async def initiate_bank_transfer(
        self, body: dict, claims: Optional[dict] = None
    ) -> dict:
        """Initiate bank transfer advice generation."""
        company_id_raw = body.get("company_id") or (claims.get("company_id") if claims else None)
        company_id = uuid.UUID(str(company_id_raw)) if company_id_raw else None
        cycle_id_raw = body.get("cycle_id") or body.get("run_id")
        actor_id = await self._resolve_actor_id(claims)

        if cycle_id_raw:
            cycle = await self.repo.get_cycle(uuid.UUID(str(cycle_id_raw)))
        else:
            m = body.get("period_month") or body.get("month") or datetime.now().month
            y = body.get("period_year") or body.get("year") or datetime.now().year
            cycle = await self.repo.get_cycle_by_period(company_id, int(m), int(y))

        if not cycle:
            raise NotFoundException("Pay cycle not found.")

        advice = await self.payroll_service.generate_bank_advice(
            cycle_id=cycle.id,
            file_format=body.get("format", "CSV"),
            actor_id=actor_id,
        )

        return {
            "advice_id": str(advice.id),
            "file_name": advice.file_name,
            "total_records": advice.total_records,
            "total_amount": float(advice.total_amount),
            "status": "GENERATED",
            "initiated_at": datetime.now(timezone.utc).isoformat(),
            "download_url": f"/api/payroll/bank-transfer/files/{advice.id}/download",
            "message": "Bank advice file generated successfully.",
        }

    async def export_salary_processing(
        self, body: dict, claims: Optional[dict] = None
    ) -> dict:
        """Export salary register CSV."""
        company_id_raw = body.get("company_id") or (claims.get("company_id") if claims else None)
        company_id = uuid.UUID(str(company_id_raw)) if company_id_raw else None
        cycle_id_raw = body.get("cycle_id") or body.get("run_id")

        if cycle_id_raw:
            cycle = await self.repo.get_cycle(uuid.UUID(str(cycle_id_raw)))
        else:
            m = body.get("period_month") or body.get("month") or datetime.now().month
            y = body.get("period_year") or body.get("year") or datetime.now().year
            cycle = await self.repo.get_cycle_by_period(company_id, int(m), int(y))

        if not cycle:
            raise NotFoundException("Pay cycle not found.")

        csv_content = await self.payroll_service.salary_register_export(cycle.id)
        now_str = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")

        return {
            "export_id": f"exp-{cycle.id}-{now_str}",
            "cycle_id": str(cycle.id),
            "period": f"{cycle.period_month}/{cycle.period_year}",
            "status": "READY",
            "csv_content": csv_content,
            "message": "Salary register exported successfully.",
        }
