"""Service for Full & Final Settlement (FnF) workflow."""

from __future__ import annotations

import hashlib
import io
import logging
import uuid
from datetime import UTC, date, datetime
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import desc, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.exit import EmployeeExit
from app.models.payroll_models import (
    ArrearLedger,
    FullAndFinalSettlement,
    PayrollPaymentTransaction,
    VariableInput,
)
from app.schemas.payroll_v2.full_and_final import ExitDetails
from app.services.payroll.attendance_integration_service import _table_available
from app.services.payroll.audit_service import PayrollAuditService
from app.services.payroll.money import paise_to_rupees, round_paise, rupees_to_paise
from app.services.payroll.state_machine import FnFStateMachine

logger = logging.getLogger(__name__)


class FullAndFinalService:
    """Business logic for employee exit Full & Final settlements (P-04 & P-05)."""

    @staticmethod
    async def sync_exit_projection(session: AsyncSession, settlement: FullAndFinalSettlement) -> None:
        """Keep an existing compatibility row synchronized to Payroll V2."""
        if settlement.exit_id is None:
            return
        linked = (await session.execute(select(EmployeeExit.id).where(
            EmployeeExit.id == settlement.exit_id,
            EmployeeExit.employee_id == settlement.employee_id,
            EmployeeExit.company_id == settlement.company_id,
            EmployeeExit.is_deleted.is_(False),
        ))).scalar_one_or_none()
        if linked is None:
            raise HTTPException(status_code=409, detail="Invalid linked exit for FnF projection.")
        from app.models.exit import FnfSettlement
        legacy = (await session.execute(
            select(FnfSettlement).where(FnfSettlement.exit_id == settlement.exit_id).with_for_update()
        )).scalar_one_or_none()
        if legacy is None:
            return
        if legacy.payroll_settlement_id not in (None, settlement.id):
            raise HTTPException(status_code=409, detail="Exit FnF projection points to a different Payroll V2 settlement.")
        from app.services.exit_service import ExitService
        ExitService._sync_legacy_fnf_projection(legacy, settlement)

    @classmethod
    async def get_settlement(
        cls,
        session: AsyncSession,
        fnf_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
        *,
        lock: bool = False,
    ) -> FullAndFinalSettlement:
        if company_id is None:
            raise HTTPException(status_code=403, detail="Organization context is required.")
        stmt = select(FullAndFinalSettlement).where(
            FullAndFinalSettlement.id == fnf_id,
            FullAndFinalSettlement.company_id == company_id,
        )
        if lock:
            stmt = stmt.with_for_update()
        res = await session.execute(stmt.execution_options(populate_existing=True))
        item = res.scalar_one_or_none()
        if not item:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Full & Final settlement '{fnf_id}' not found.",
            )
        return item

    @classmethod
    async def list_settlements(
        cls,
        session: AsyncSession,
        company_id: Optional[uuid.UUID] = None,
        status_filter: Optional[str] = None,
        department: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        limit: int = 20,
    ) -> dict[str, Any]:
        stmt = (
            select(FullAndFinalSettlement)
            .join(Employee, FullAndFinalSettlement.employee_id == Employee.id)
        )
        if company_id is None:
            raise HTTPException(status_code=403, detail="Organization context is required.")
        if page < 1 or not 1 <= limit <= 100:
            raise HTTPException(status_code=422, detail="Invalid pagination.")
        stmt = stmt.where(FullAndFinalSettlement.company_id == company_id, Employee.company_id == company_id)
        if status_filter:
            stmt = stmt.where(func.upper(FullAndFinalSettlement.status) == status_filter.upper())
        if department:
            stmt = stmt.where(Employee.department == department)
        if search:
            stmt = stmt.where(
                or_(
                    Employee.first_name.ilike(f"%{search}%"),
                    Employee.last_name.ilike(f"%{search}%"),
                    Employee.employee_id.ilike(f"%{search}%"),
                )
            )

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await session.execute(count_stmt)).scalar() or 0

        offset = max(0, (page - 1) * limit)
        stmt = stmt.order_by(desc(FullAndFinalSettlement.created_at)).offset(offset).limit(limit)
        items = (await session.execute(stmt)).scalars().all()

        return {
            "items": items,
            "total": total,
            "page": page,
            "limit": limit,
        }

    @classmethod
    async def _compute_real_breakup(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        employee_id: uuid.UUID,
        last_working_date: date,
        resignation_date: Optional[date],
        notice_required: Optional[int],
        notice_served: Optional[int],
        exit_id: Optional[uuid.UUID] = None,
    ) -> dict[str, Any]:
        from app.services.fnf_calculation_service import FnfCalculationService

        if company_id is None:
            raise HTTPException(status_code=403, detail="Organization context is required.")
        scoped_employee = await session.scalar(select(Employee.id).where(
            Employee.id == employee_id, Employee.company_id == company_id,
            Employee.is_deleted.is_(False),
        ))
        if scoped_employee is None:
            raise HTTPException(status_code=404, detail="Employee not found in this organization.")
        exit_obj = None
        if exit_id is not None:
            exit_obj = (await session.execute(select(EmployeeExit).join(
                Employee, Employee.id == EmployeeExit.employee_id
            ).where(
                EmployeeExit.id == exit_id,
                EmployeeExit.employee_id == employee_id,
                EmployeeExit.company_id == company_id,
                Employee.company_id == company_id,
                EmployeeExit.is_deleted.is_(False), Employee.is_deleted.is_(False),
            ))).scalar_one_or_none()
            if exit_obj is None:
                raise HTTPException(status_code=404, detail="Valid linked exit not found.")
        try:
            breakup = await FnfCalculationService(session).calculate_settlement_for_employee(
                employee_id=employee_id, last_working_date=last_working_date,
                resignation_date=resignation_date, exit_id=exit_id, exit_obj=exit_obj,
                required_notice_days=notice_required, served_notice_days=notice_served,
            )
            cls._validate_breakup(breakup)
            if breakup.get("employee_id") != str(employee_id):
                raise ValueError("Calculated settlement employee mismatch.")
            if breakup.get("exit_id") != (str(exit_id) if exit_id else None):
                raise ValueError("Calculated settlement exit mismatch.")
            return breakup
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @staticmethod
    def _validate_breakup(breakup: dict[str, Any]) -> None:
        earnings = ("pending_salary_paise", "prorated_salary_paise", "arrears_paise", "leave_encashment_paise", "gratuity_paise", "bonus_paise", "incentives_paise", "reimbursements_paise", "notice_payout_paise")
        deductions = ("notice_recovery_paise", "total_loan_recovery_paise", "asset_recovery_paise", "statutory_pf_paise", "statutory_esi_paise", "professional_tax_paise", "tds_paise", "other_deductions_paise")
        keys = earnings + deductions + ("gross_earnings_paise", "total_deductions_paise", "net_payable_paise")
        if any(type(breakup.get(key)) is not int for key in keys):
            raise ValueError("Settlement requires exact integer-paise amounts.")
        if any(breakup[key] < 0 for key in earnings + deductions):
            raise ValueError("Negative earning or deduction component requires reconciliation.")
        gross = sum(breakup[key] for key in earnings)
        deductions_total = sum(breakup[key] for key in deductions)
        if (gross, deductions_total, gross - deductions_total) != (breakup["gross_earnings_paise"], breakup["total_deductions_paise"], breakup["net_payable_paise"]):
            raise ValueError("Settlement monetary breakdown does not reconcile.")

    @staticmethod
    def _require_actor(user_id):
        if not isinstance(user_id, uuid.UUID) or not user_id.int:
            raise HTTPException(status_code=403, detail="Authenticated financial actor required.")

    @classmethod
    def _validate_snapshot(cls, settlement):
        """Validate current-format preview identity and exact totals, without authorizing payment."""
        breakup = settlement.settlement_breakup
        if (not isinstance(breakup, dict)
                or type(breakup.get("source_manifest_version")) is not int
                or breakup["source_manifest_version"] != 1):
            raise HTTPException(status_code=409, detail="Recalculate the settlement using the current source manifest.")
        try:
            cls._validate_breakup(breakup)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if (breakup.get("employee_id") != str(settlement.employee_id)
                or breakup.get("exit_id") != (str(settlement.exit_id) if settlement.exit_id else None)
                or breakup.get("last_working_date") != settlement.last_working_date.isoformat()):
            raise HTTPException(status_code=409, detail="Settlement snapshot identity or exit date mismatch.")
        if any(type(getattr(settlement, field)) is not int or getattr(settlement, field) != breakup[field]
               for field in ("gross_earnings_paise", "total_deductions_paise", "net_payable_paise")):
            raise HTTPException(status_code=409, detail="Settlement totals differ from approved breakdown.")
        for field in ("finalization_blockers", "financial_sources", "withheld_financial_sources"):
            if not isinstance(breakup.get(field), list):
                raise HTTPException(status_code=409, detail="Incomplete financial source manifest; recalculate settlement.")
        if type(breakup.get("calculation_is_provisional")) is not bool:
            raise HTTPException(status_code=409, detail="Missing financial calculation status; recalculate settlement.")
        if any(not isinstance(code, str) or not code for code in breakup["finalization_blockers"]):
            raise HTTPException(status_code=409, detail="Invalid reconciliation blocker manifest.")
        return breakup

    @classmethod
    def _require_reconciled_breakup(cls, settlement, *, gratuity_authorized=False):
        breakup = cls._validate_snapshot(settlement)
        # Phase one has no FnF posting adapter. Withheld amounts are NOT evidence
        # of bank payment and cannot be silently treated as reconciled.
        blockers = set(breakup["finalization_blockers"])
        from app.services.payroll.fnf_gratuity_values import gratuity_posting_blockers
        blockers.update(gratuity_posting_blockers(breakup))
        if gratuity_authorized:
            # Only the DB-backed path can set this argument. Entitlement does
            # not attest tax, final statutory reconciliation or other sources.
            from app.services.payroll.gratuity_authorization_service import ATTESTABLE
            blockers.difference_update(ATTESTABLE | {'GRATUITY_VERIFIED_ENTITLEMENT_REQUIRED'})
        if breakup["withheld_financial_sources"]:
            blockers.add("WITHHELD_FINANCIAL_SOURCES_REQUIRE_RECONCILIATION")
        if breakup["financial_sources"]:
            blockers.add("FNF_SOURCE_CONSUMPTION_NOT_IMPLEMENTED")
        if breakup["calculation_is_provisional"]:
            blockers.add("PROVISIONAL_FNF_CALCULATION")
        if blockers:
            raise HTTPException(status_code=409, detail={
                "message": "Financial source reconciliation is required; the initial source registry does not authorize FnF settlement.",
                "code": "FNF_RECONCILIATION_REQUIRED",
                "blockers": sorted(blockers),
            })
        if settlement.net_payable_paise <= 0:
            raise HTTPException(status_code=409, detail="Zero/negative settlement requires a separate authorized closure workflow.")

    @classmethod
    async def _require_reconciled_for_posting(cls, session, settlement):
        br = getattr(settlement, 'settlement_breakup', None)
        if isinstance(br, dict) and type(br.get('gratuity_paise')) is int and br['gratuity_paise'] > 0:
            from app.services.payroll.gratuity_authorization_service import current_authorization
            if (session.get_bind().dialect.name == 'postgresql' and
                    await session.scalar(text("SELECT to_regclass('fnf_gratuity_authorizations')").execution_options(tenant_safe=True))):
                authorization = await current_authorization(session, settlement)
                if authorization is not None:
                    return cls._require_reconciled_breakup(settlement, gratuity_authorized=True)
        return cls._require_reconciled_breakup(settlement)

    @classmethod
    async def _assert_current_snapshot(cls, session, settlement):
        cls._validate_snapshot(settlement)
        fresh = await cls._compute_real_breakup(
            session, company_id=settlement.company_id, employee_id=settlement.employee_id,
            last_working_date=settlement.last_working_date,
            resignation_date=settlement.resignation_date,
            notice_required=settlement.notice_period_days_required,
            notice_served=settlement.notice_period_days_served,
            exit_id=settlement.exit_id,
        )
        if fresh != settlement.settlement_breakup:
            raise HTTPException(status_code=409, detail="Financial inputs changed; reject if approved, recalculate and submit for review again.")

    @classmethod
    async def create_settlement(
        cls,
        session: AsyncSession,
        employee_id: uuid.UUID,
        exit_details: ExitDetails,
        remarks: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        exit_id: Optional[uuid.UUID] = None,
        initial_status: str = "DRAFT",
        commit: bool = True,
    ) -> FullAndFinalSettlement:
        cls._require_actor(user_id)
        if company_id is None:
            raise HTTPException(status_code=403, detail="Organization context is required.")
        emp = (await session.execute(select(Employee).where(
            Employee.id == employee_id, Employee.company_id == company_id,
            Employee.is_deleted.is_(False),
        ))).scalar_one_or_none()
        if emp is None:
            raise HTTPException(status_code=404, detail="Employee not found in this organization.")
        target_company_id = company_id
        if exit_details.last_working_date < exit_details.resignation_date:
            raise HTTPException(status_code=422, detail="Invalid exit dates.")
        if min(exit_details.notice_period_days_required, exit_details.notice_period_days_served) < 0 or exit_details.shortfall_days != max(0, exit_details.notice_period_days_required - exit_details.notice_period_days_served):
            raise HTTPException(status_code=422, detail="Invalid notice period details.")
        if session.get_bind().dialect.name == "postgresql":
            key = int.from_bytes(hashlib.sha256(f"fnf-create:{company_id}:{employee_id}".encode()).digest()[:8], "big", signed=True)
            if not await session.scalar(text("SELECT pg_try_advisory_xact_lock(:key)").execution_options(tenant_safe=True), {"key": key}):
                raise HTTPException(status_code=409, detail="Concurrent FnF creation in progress.")
        if exit_id is None:
            active = (await session.execute(select(EmployeeExit).where(
                EmployeeExit.employee_id == employee_id, EmployeeExit.company_id == company_id,
                EmployeeExit.is_deleted.is_(False),
                EmployeeExit.status.notin_(("CANCELLED", "MANAGER_REJECTED", "HR_REJECTED", "COMPLETED")),
            ).limit(2))).scalars().all()
            if len(active) > 1:
                raise HTTPException(status_code=409, detail="Multiple active exits require reconciliation.")
            if active:
                exit_id = active[0].id
        if exit_id is not None:
            linked_exit = (await session.execute(select(EmployeeExit).where(
                EmployeeExit.id == exit_id, EmployeeExit.employee_id == employee_id,
                EmployeeExit.company_id == company_id, EmployeeExit.is_deleted.is_(False),
            ))).scalar_one_or_none()
            if linked_exit is None:
                raise HTTPException(status_code=404, detail="Valid linked exit not found.")
            if linked_exit.status in {"CANCELLED", "MANAGER_REJECTED", "HR_REJECTED", "COMPLETED", "SETTLED"} or linked_exit.last_working_date != exit_details.last_working_date:
                raise HTTPException(status_code=409, detail="Linked exit is not eligible for a new settlement.")
            if linked_exit.notice_period_days_required is not None and linked_exit.notice_period_days_required != exit_details.notice_period_days_required:
                raise HTTPException(status_code=409, detail="Notice requirement differs from approved exit.")
            if linked_exit.notice_period_days_served is not None and linked_exit.notice_period_days_served != exit_details.notice_period_days_served:
                raise HTTPException(status_code=409, detail="Notice served differs from approved exit.")
            existing = (await session.execute(select(FullAndFinalSettlement.id).where(FullAndFinalSettlement.exit_id == exit_id).limit(1))).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail="FnF settlement already exists for this exit.")

        if initial_status not in {"DRAFT", "CALCULATED"}:
            raise HTTPException(status_code=422, detail="Initial settlement status must be DRAFT or CALCULATED.")

        # Prevent duplicate active FnF settlement for the same employee
        dup = (
            await session.execute(
                select(FullAndFinalSettlement.id).where(
                    FullAndFinalSettlement.employee_id == employee_id,
                    FullAndFinalSettlement.company_id == target_company_id,
                    FullAndFinalSettlement.status.notin_(("CANCELLED", "REJECTED")),
                ).limit(1)
            )
        ).scalar_one_or_none()
        if dup is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An active Full & Final settlement already exists for this employee.",
            )

        breakup = await cls._compute_real_breakup(
            session,
            company_id=target_company_id,
            employee_id=employee_id,
            last_working_date=exit_details.last_working_date,
            resignation_date=exit_details.resignation_date,
            notice_required=exit_details.notice_period_days_required,
            notice_served=exit_details.notice_period_days_served,
            exit_id=exit_id,
        )

        settlement = FullAndFinalSettlement(
            id=uuid.uuid4(),
            employee_id=employee_id,
            company_id=target_company_id,
            exit_id=exit_id or (uuid.UUID(breakup["exit_id"]) if breakup.get("exit_id") else None),
            resignation_date=exit_details.resignation_date,
            last_working_date=exit_details.last_working_date,
            exit_type=exit_details.exit_type,
            reason=exit_details.reason,
            notice_period_days_required=exit_details.notice_period_days_required,
            notice_period_days_served=exit_details.notice_period_days_served,
            shortfall_days=exit_details.shortfall_days,
            status=initial_status,
            created_by=user_id,
            gross_earnings_paise=int(breakup["gross_earnings_paise"]),
            total_deductions_paise=int(breakup["total_deductions_paise"]),
            net_payable_paise=int(breakup["net_payable_paise"]),
            paid_amount_paise=0,
            payment_status="PENDING",
            settlement_breakup=breakup,
            remarks=remarks,
        )
        session.add(settlement)
        await session.flush()

        await PayrollAuditService.log_event(
            session=session,
            entity_type="FullAndFinalSettlement",
            entity_id=settlement.id,
            action="CREATE",
            company_id=target_company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=None,
            after_status=initial_status,
            reason=remarks or "Created F&F settlement request",
        )
        if commit:
            await session.commit()
            await session.refresh(settlement)
        return settlement

    @classmethod
    async def calculate_settlement(
        cls,
        session: AsyncSession,
        fnf_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> FullAndFinalSettlement:
        """Recalculate all FnF components from live records and transition DRAFT|REJECTED|CALCULATED -> CALCULATED."""
        cls._require_actor(user_id)
        settlement = await cls.get_settlement(session, fnf_id, company_id=company_id, lock=True)
        FnFStateMachine.assert_mutable(settlement.status)
        old_status = settlement.status
        FnFStateMachine.assert_transition(old_status, "CALCULATED", context="calculate_settlement")

        breakup = await cls._compute_real_breakup(
            session,
            company_id=settlement.company_id,
            employee_id=settlement.employee_id,
            last_working_date=settlement.last_working_date,
            resignation_date=settlement.resignation_date,
            notice_required=settlement.notice_period_days_required,
            notice_served=settlement.notice_period_days_served,
            exit_id=settlement.exit_id,
        )
        settlement.gross_earnings_paise = int(breakup["gross_earnings_paise"])
        settlement.total_deductions_paise = int(breakup["total_deductions_paise"])
        settlement.net_payable_paise = int(breakup["net_payable_paise"])
        settlement.settlement_breakup = breakup
        settlement.statement_path = None
        settlement.settlement_sheet_hash = None
        # Prior approvals/reviews apply only to the old calculation. Audit log
        # remains immutable; reset the current projection before resubmission.
        settlement.reviewed_by = None
        settlement.reviewed_at = None
        settlement.approved_by = None
        settlement.approved_at = None
        settlement.rejected_by = None
        settlement.rejected_at = None
        settlement.rejection_reason = None
        settlement.status = "CALCULATED"
        if user_id is not None:
            settlement.processed_by = user_id
        await cls.sync_exit_projection(session, settlement)

        await PayrollAuditService.log_event(
            session=session,
            entity_type="FullAndFinalSettlement",
            entity_id=settlement.id,
            action="CALCULATE",
            company_id=settlement.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="CALCULATED",
            reason=f"Calculated FnF settlement (net={settlement.net_payable_paise} paise)",
        )
        await session.commit()
        await session.refresh(settlement)
        return settlement

    @classmethod
    async def submit_for_review(
        cls,
        session: AsyncSession,
        fnf_id: uuid.UUID,
        remarks: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> FullAndFinalSettlement:
        """Transition CALCULATED -> UNDER_REVIEW for independent maker-checker review."""
        cls._require_actor(user_id)
        settlement = await cls.get_settlement(session, fnf_id, company_id=company_id, lock=True)
        old_status = settlement.status
        FnFStateMachine.assert_transition(old_status, "UNDER_REVIEW", context="submit_for_review")
        await cls._assert_current_snapshot(session, settlement)

        settlement.status = "UNDER_REVIEW"
        settlement.reviewed_by = user_id
        settlement.reviewed_at = datetime.now(UTC)
        if remarks:
            settlement.remarks = remarks
        await cls.sync_exit_projection(session, settlement)
        if user_id is not None and settlement.processed_by is None:
            settlement.processed_by = user_id

        await PayrollAuditService.log_event(
            session=session,
            entity_type="FullAndFinalSettlement",
            entity_id=settlement.id,
            action="SUBMIT_REVIEW",
            company_id=settlement.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="UNDER_REVIEW",
            reason=remarks or "Submitted F&F settlement for review",
        )
        await session.commit()
        await session.refresh(settlement)
        return settlement

    @classmethod
    async def approve_settlement(
        cls,
        session: AsyncSession,
        fnf_id: uuid.UUID,
        remarks: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> FullAndFinalSettlement:
        cls._require_actor(user_id)
        settlement = await cls.get_settlement(session, fnf_id, company_id=company_id, lock=True)
        old_status = settlement.status
        FnFStateMachine.assert_transition(old_status, "APPROVED", context="approve_settlement")

        from app.services.fnf_calculation_service import FnfCalculationService

        await FnfCalculationService.enforce_settlement_maker_checker(
            session,
            settlement=settlement,
            approver_id=user_id,
            actor_role=user_role,
            action="APPROVE",
        )

        # Approval of an unchanged provisional preview is a review decision,
        # not permission to finalize or disburse money.
        await cls._assert_current_snapshot(session, settlement)
        settlement.status = "APPROVED"
        settlement.approved_by = user_id
        settlement.approved_at = datetime.now(UTC)
        if remarks:
            settlement.remarks = remarks
        await cls.sync_exit_projection(session, settlement)

        await PayrollAuditService.log_event(
            session=session,
            entity_type="FullAndFinalSettlement",
            entity_id=settlement.id,
            action="APPROVE",
            company_id=settlement.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="APPROVED",
            reason=remarks or "Approved F&F settlement",
        )
        await session.commit()
        await session.refresh(settlement)
        return settlement

    @classmethod
    async def finalize_settlement(
        cls,
        session: AsyncSession,
        fnf_id: uuid.UUID,
        notes: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> FullAndFinalSettlement:
        # This command owns the transaction. A failure must not leave partial
        # settlement/exit/audit writes available for a later caller commit.
        try:
            cls._require_actor(user_id)
            settlement = await cls.get_settlement(session, fnf_id, company_id=company_id, lock=True)
            old_status = settlement.status
            FnFStateMachine.assert_transition(old_status, "FINALIZED", context="finalize_settlement")

            # Maker-checker: finalization cannot be performed by the original maker/creator alone
            from app.services.fnf_calculation_service import FnfCalculationService
            await FnfCalculationService.enforce_settlement_maker_checker(
                session,
                settlement=settlement,
                approver_id=user_id,
                actor_role=user_role,
                action="FINALIZE",
            )

            await cls._require_reconciled_for_posting(session, settlement)
            # Same transaction lock as regular payroll. Recompute after acquiring
            # it, not before; do not release until settlement commit or rollback.
            from app.services.payroll.salary_ownership_service import SalaryOwnershipService
            await SalaryOwnershipService.acquire(session, company_id=settlement.company_id,
                start=settlement.last_working_date, end=settlement.last_working_date)
            await cls._assert_current_snapshot(session, settlement)
            await cls._write_finalization(session, settlement, notes=notes, user_id=user_id,
                                          user_role=user_role, old_status=old_status)
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
        await session.refresh(settlement)
        return settlement

    @classmethod
    async def _write_finalization(cls, session, settlement, *, notes, user_id, user_role, old_status):
        """Shared status, exit projection and audit writes; caller owns transaction.

        Call only after source, actor, snapshot and payment-state validation.
        """
        settlement.status = "FINALIZED"
        settlement.finalized_by = user_id
        settlement.finalized_at = datetime.now(UTC)
        settlement.notes = notes

        if settlement.exit_id is not None:
            from app.models.exit import EmployeeExit
            from app.core.exit_state_machine import ExitStatus, validate_transition
            exit_obj = (await session.execute(
                select(EmployeeExit).where(
                    EmployeeExit.id == settlement.exit_id,
                    EmployeeExit.employee_id == settlement.employee_id,
                    EmployeeExit.company_id == settlement.company_id,
                    EmployeeExit.is_deleted.is_(False),
                ).with_for_update()
            )).scalar_one_or_none()
            if exit_obj is None or exit_obj.last_working_date != settlement.last_working_date:
                raise HTTPException(status_code=409, detail="Linked exit missing or dates inconsistent.")
            if exit_obj.status in (ExitStatus.SETTLED.value, ExitStatus.COMPLETED.value):
                raise HTTPException(status_code=409, detail="Exit is already settled or completed.")
            if exit_obj.status not in (
                ExitStatus.FNF_FINALIZED.value,
                ExitStatus.SETTLED.value,
                ExitStatus.COMPLETED.value,
            ):
                transition = validate_transition(exit_obj.status, ExitStatus.FNF_FINALIZED.value)
                if not transition.allowed:
                    raise HTTPException(status_code=409, detail=transition.reason or "Exit cannot advance to FNF_FINALIZED.")
                old_exit_status = exit_obj.status
                exit_obj.status = ExitStatus.FNF_FINALIZED.value
                if await _table_available(session, "audit_logs"):
                    from app.models.audit_log import create_audit_entry
                    import json
                    session.add(create_audit_entry(
                        action="EXIT_STATUS_TRANSITION",
                        company_id=exit_obj.company_id,
                        user_id=user_id,
                        actor_id=str(user_id) if user_id else None,
                        entity_type="EmployeeExit",
                        entity_id=str(exit_obj.id),
                        details="Payroll V2 Full & Final settlement finalized.",
                        metadata_json=json.dumps({"from_status": old_exit_status, "to_status": ExitStatus.FNF_FINALIZED.value}),
                    ))
        await cls.sync_exit_projection(session, settlement)

        # Do not bulk lock/consume unrelated variable inputs or arrear_ledgers.
        # A coordinated reservation protocol with regular payroll is required.
        # _require_reconciled_breakup rejects any shared/unverified sources.

        audit = await PayrollAuditService.log_event(
            session=session,
            entity_type="FullAndFinalSettlement",
            entity_id=settlement.id,
            action="FINALIZE",
            company_id=settlement.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="FINALIZED",
            reason=notes or "Finalized F&F settlement",
        )
        from sqlalchemy import inspect
        if not inspect(audit).persistent:
            raise HTTPException(status_code=503, detail="Finalization audit could not be persisted; rollback required.")

    @classmethod
    async def finalize_remaining_review(cls, session, *, company_id, fnf_id, actor_id, period_id):
        """Exercise real finalization writes atomically with remaining-source review posting.

        No route or production authorization. Adapter verifies the disposable DB,
        synthetic snapshot, maker/checker and exact source ownership. No bank payment.
        """
        from app.services.payroll.fnf_remaining_posting_service import FnfRemainingPostingService
        from app.models.user import User
        from app.services.fnf_calculation_service import FnfCalculationService
        async with FnfRemainingPostingService.posting_transaction(session,
            company_id=company_id, fnf_id=fnf_id, actor_id=actor_id, period_id=period_id) as settlement:
            old_status = settlement.status
            FnFStateMachine.assert_transition(old_status, "FINALIZED", context="finalize_remaining_review")
            actor = await session.get(User, actor_id)
            role = str(getattr(actor.role, 'value', actor.role))
            await FnfCalculationService.enforce_settlement_maker_checker(session, settlement=settlement,
                approver_id=actor_id, actor_role=role, action="FINALIZE")
            await cls._write_finalization(session, settlement, notes="Disposable remaining-source review",
                                          user_id=actor_id, user_role=role, old_status=old_status)
        # Explicitly no commit; the caller may verify and roll back all writes.
        return settlement

    @classmethod
    async def initiate_payment(
        cls,
        session: AsyncSession,
        fnf_id: uuid.UUID,
        *,
        payment_reference: Optional[str] = None,
        notes: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> FullAndFinalSettlement:
        """Transition FINALIZED -> PAYMENT_PENDING before confirmed bank UTR reconciliation."""
        cls._require_actor(user_id)
        settlement = await cls.get_settlement(session, fnf_id, company_id=company_id, lock=True)
        old_status = settlement.status
        FnFStateMachine.assert_transition(old_status, "PAYMENT_PENDING", context="initiate_payment")
        if str(settlement.payment_status or "").upper() == "PAID":
            raise HTTPException(status_code=409, detail="FnF settlement has already been paid.")

        await cls._require_reconciled_for_posting(session, settlement)
        if not await _table_available(session, "payroll_payment_transactions"):
            raise HTTPException(status_code=503, detail="Payment ledger unavailable.")
        if int(settlement.paid_amount_paise or 0) != 0:
            raise HTTPException(status_code=409, detail="Existing payment requires reconciliation.")
        now = datetime.now(UTC)
        settlement.status = "PAYMENT_PENDING"
        settlement.payment_status = "INITIATED"
        settlement.payment_initiated_by = user_id
        settlement.payment_initiated_at = now
        if payment_reference:
            settlement.payment_reference = payment_reference.strip()
        if notes:
            settlement.notes = notes
        await cls.sync_exit_projection(session, settlement)

        await PayrollAuditService.log_event(
            session=session,
            entity_type="FullAndFinalSettlement",
            entity_id=settlement.id,
            action="PAYMENT_INITIATE",
            company_id=settlement.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="PAYMENT_PENDING",
            reason=notes or "Initiated F&F settlement disbursement",
        )
        await session.commit()
        await session.refresh(settlement)
        return settlement

    @classmethod
    async def confirm_payment(
        cls,
        session: AsyncSession,
        fnf_id: uuid.UUID,
        *,
        payment_reference: str,
        amount_paise: Optional[int] = None,
        payment_date_val: Optional[date] = None,
        bank_utr: Optional[str] = None,
        evidence_notes: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
        commit: bool = True,
    ) -> FullAndFinalSettlement:
        """Confirm bank payment for FINALIZED/PAYMENT_PENDING FnF settlement with UTR, exact amount & maker-checker."""
        cls._require_actor(user_id)
        settlement = await cls.get_settlement(session, fnf_id, company_id=company_id, lock=True)
        old_status = settlement.status
        clean_ref = str(payment_reference or "").strip()
        clean_utr = str(bank_utr or "").strip()
        if not (4 <= len(clean_ref) <= 150 and 4 <= len(clean_utr) <= 150):
            raise HTTPException(status_code=422, detail="Valid reference and bank UTR required.")
        if payment_date_val is not None and payment_date_val > date.today():
            raise HTTPException(status_code=422, detail="Payment date cannot be in the future.")
        if not await _table_available(session, "payroll_payment_transactions"):
            raise HTTPException(status_code=503, detail="Payment ledger unavailable.")
        has_ppt = True
        expected_paise = int(settlement.net_payable_paise or 0)
        if type(amount_paise) is not int or expected_paise <= 0 or amount_paise != expected_paise:
            raise HTTPException(status_code=422, detail="Actual positive payment amount must equal approved net paise.")
        paid_now_paise = amount_paise
        clean_idem = str(idempotency_key or "").strip() or "fnf:" + hashlib.sha256(f"{settlement.id}:{clean_utr}".encode()).hexdigest()
        if len(clean_idem) > 150:
            raise HTTPException(status_code=422, detail="Idempotency key too long.")
        existing_tx = (await session.execute(select(PayrollPaymentTransaction).where(
            PayrollPaymentTransaction.company_id == settlement.company_id,
            PayrollPaymentTransaction.idempotency_key == clean_idem,
        ))).scalar_one_or_none()
        if existing_tx is not None:
            if (existing_tx.fnf_id != settlement.id or existing_tx.employee_id != settlement.employee_id
                or existing_tx.transaction_reference != clean_ref or existing_tx.utr_number != clean_utr
                or existing_tx.paid_amount_paise != paid_now_paise or existing_tx.expected_amount_paise != expected_paise
                or (payment_date_val is not None and existing_tx.payment_date != payment_date_val)
                or (evidence_notes is not None and existing_tx.evidence_notes != evidence_notes)):
                raise HTTPException(status_code=409, detail="Idempotency key reused with different payment details.")
            if (existing_tx.status == "PAID" and settlement.status in {"PAID", "SETTLED"}
                and settlement.payment_status == "PAID" and settlement.paid_amount_paise == paid_now_paise
                and settlement.payment_reference == clean_ref and settlement.payment_utr == clean_utr):
                if commit:
                    await session.commit()
                    await session.refresh(settlement)
                return settlement
            raise HTTPException(status_code=409, detail="Existing transaction requires reconciliation.")
        if old_status not in FnFStateMachine.PAYMENT_ELIGIBLE_STATUSES:
            raise HTTPException(status_code=409, detail=f"Payment not allowed in status {old_status}.")
        if settlement.payment_status == "PAID" or int(settlement.paid_amount_paise or 0) != 0:
            raise HTTPException(status_code=409, detail="Existing payment requires reconciliation.")
        await cls._require_reconciled_for_posting(session, settlement)
        if not str(evidence_notes or "").strip():
            raise HTTPException(status_code=422, detail="Authorized bank reconciliation evidence is required.")
        if payment_date_val is None:
            raise HTTPException(status_code=422, detail="Actual bank payment date is required.")

        # Cross-field duplicates (a new reference matching an old UTR, or vice
        # versa) are duplicates too. Transaction advisory locks serialize the
        # check across concurrent settlements on PostgreSQL.
        lock_values = sorted({clean_ref, clean_utr})
        if session.get_bind().dialect.name == "postgresql":
            for value in lock_values:
                lock_id = int.from_bytes(
                    hashlib.sha256(("payroll-fnf-payment:" + value).encode("utf-8")).digest()[:8],
                    "big",
                    signed=True,
                )
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_id)").execution_options(tenant_safe=True),
                    {"lock_id": lock_id},
                )

        dup_ref = (
            await session.execute(
                select(FullAndFinalSettlement.id).where(
                    FullAndFinalSettlement.company_id == settlement.company_id,
                    or_(
                        FullAndFinalSettlement.payment_reference.in_(lock_values),
                        FullAndFinalSettlement.payment_utr.in_(lock_values),
                    ),
                    FullAndFinalSettlement.id != settlement.id,
                    FullAndFinalSettlement.payment_status == "PAID",
                ).limit(1)
            )
        ).scalar_one_or_none()
        if dup_ref is not None:
            raise HTTPException(status_code=409, detail=f"Payment reference '{clean_ref}' is already reconciled on another settlement.")

        duplicate_tx = (await session.execute(select(PayrollPaymentTransaction.id).where(
            PayrollPaymentTransaction.company_id == settlement.company_id,
            or_(PayrollPaymentTransaction.transaction_reference.in_(lock_values), PayrollPaymentTransaction.utr_number.in_(lock_values)),
        ).limit(1))).scalar_one_or_none()
        if duplicate_tx is not None:
            raise HTTPException(status_code=409, detail="Reference or UTR already exists in payment ledger.")

        from app.api.payroll.permissions import enforce_maker_checker
        await enforce_maker_checker(
            session,
            entity_type="FullAndFinalSettlement",
            entity_id=settlement.id,
            company_id=settlement.company_id,
            maker_ids=[settlement.created_by, settlement.processed_by, settlement.payment_initiated_by],
            approver_id=user_id,
            actor_role=user_role,
            action="PAYMENT_RECONCILE",
            before_status=old_status,
            reason=evidence_notes or f"Confirmed FnF UTR {clean_utr}",
        )

        now = datetime.now(UTC)
        settlement.status = "PAID"
        settlement.payment_status = "PAID"
        settlement.paid_amount_paise = paid_now_paise
        settlement.payment_reference = clean_ref
        settlement.payment_utr = clean_utr
        settlement.payment_evidence = evidence_notes
        settlement.payment_date = payment_date_val or date.today()
        settlement.payment_confirmed_by = user_id
        settlement.payment_confirmed_at = now
        settlement.settled_at = now
        await cls.sync_exit_projection(session, settlement)

        if has_ppt and settlement.company_id is not None:
            session.add(
                PayrollPaymentTransaction(
                    id=uuid.uuid4(),
                    company_id=settlement.company_id,
                    entity_type="FNF",
                    fnf_id=settlement.id,
                    employee_id=settlement.employee_id,
                    idempotency_key=clean_idem or f"fnf:{settlement.id}:{clean_utr}",
                    payment_mode="BANK_TRANSFER",
                    expected_amount_paise=expected_paise,
                    paid_amount_paise=paid_now_paise,
                    status="PAID",
                    transaction_reference=clean_ref,
                    utr_number=clean_utr,
                    evidence_notes=evidence_notes,
                    initiated_by=settlement.payment_initiated_by or settlement.created_by,
                    initiated_at=settlement.payment_initiated_at or now,
                    reconciled_by=user_id,
                    reconciled_at=now,
                    payment_date=settlement.payment_date,
                    is_immutable=True,
                    metadata_json={"currency": "INR"},
                )
            )

        await PayrollAuditService.log_event(
            session=session,
            entity_type="FullAndFinalSettlement",
            entity_id=settlement.id,
            action="PAYMENT_CONFIRMED",
            company_id=settlement.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="PAID",
            reason=evidence_notes or f"Confirmed FnF payment ref={clean_ref}",
            extra_data={"utr": clean_utr, "amount_paise": paid_now_paise},
        )
        await session.flush()
        if commit:
            await session.commit()
            await session.refresh(settlement)
        return settlement

    @classmethod
    async def reject_settlement(
        cls,
        session: AsyncSession,
        fnf_id: uuid.UUID,
        reason: str,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> FullAndFinalSettlement:
        cls._require_actor(user_id)
        settlement = await cls.get_settlement(session, fnf_id, company_id=company_id, lock=True)
        old_status = settlement.status
        FnFStateMachine.assert_transition(old_status, "REJECTED", context="reject_settlement")
        settlement.status = "REJECTED"
        settlement.rejected_by = user_id
        settlement.rejected_at = datetime.now(UTC)
        settlement.rejection_reason = reason
        await cls.sync_exit_projection(session, settlement)

        await PayrollAuditService.log_event(
            session=session,
            entity_type="FullAndFinalSettlement",
            entity_id=settlement.id,
            action="REJECT",
            company_id=settlement.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="REJECTED",
            reason=reason,
        )
        await session.commit()
        await session.refresh(settlement)
        return settlement

    @classmethod
    async def generate_statement(
        cls,
        session: AsyncSession,
        fnf_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
    ) -> tuple[bytes, str]:
        settlement = await cls.get_settlement(session, fnf_id, company_id=company_id)
        # Avoid arbitrary filesystem reads and stale PDF snapshots. The API
        # serves this fresh text statement with text/plain content type.
        emp = (await session.execute(select(Employee).where(
            Employee.id == settlement.employee_id,
            Employee.company_id == settlement.company_id,
        ))).scalar_one_or_none()
        if emp is None:
            raise HTTPException(status_code=404, detail="Settlement employee not found in this organization.")

        br = settlement.settlement_breakup if isinstance(settlement.settlement_breakup, dict) else {}

        def _fmt_p(key: str, alt_rupee_key: Optional[str] = None) -> str:
            if key in br and br[key] is not None:
                return f"Rs. {paise_to_rupees(int(br[key])):,.2f}"
            if alt_rupee_key and alt_rupee_key in br and br[alt_rupee_key] is not None:
                return f"Rs. {float(br[alt_rupee_key]):,.2f}"
            return "Rs. 0.00"

        emp_name = f"{emp.first_name} {emp.last_name}".strip() if emp else "Employee"
        try:
            cls._require_reconciled_breakup(settlement)
        except HTTPException:
            statement_warning = "UNRECONCILED / REVIEW ONLY - NOT A PAYMENT AUTHORIZATION"
        else:
            statement_warning = "Settlement statement - not bank payment evidence"
        statement_text = (
            f"FULL & FINAL SETTLEMENT STATEMENT\n"
            f"===================================\n"
            f"{statement_warning}\n"
            f"Settlement ID: {settlement.id}\n"
            f"Employee: {emp_name} ({emp.employee_id if emp else ''})\n"
            f"Resignation Date: {settlement.resignation_date}\n"
            f"Last Working Date: {settlement.last_working_date}\n"
            f"Exit Type: {settlement.exit_type}\n"
            f"Notice Required / Served: {settlement.notice_period_days_required} / {settlement.notice_period_days_served} days\n"
            f"Shortfall: {settlement.shortfall_days} days\n"
            f"Approval Status: {settlement.status}\n"
            f"Provisional / reconciliation blockers: {br.get('finalization_blockers', ['UNVERIFIED_LEGACY_SNAPSHOT'])}\n"
            f"Withheld financial sources: {len(br['withheld_financial_sources']) if isinstance(br.get('withheld_financial_sources'), list) else 'UNVERIFIED'}\n"
            f"Payment Status: {getattr(settlement, 'payment_status', 'PENDING')}\n"
            f"Payment Reference / UTR: {getattr(settlement, 'payment_utr', None) or getattr(settlement, 'payment_reference', None) or 'PENDING'}\n"
            f"-----------------------------------\n"
            f"EARNINGS\n"
            f"  Pending Salary:        {_fmt_p('pending_salary_paise', 'base_pending_salary')}\n"
            f"  Prorated Salary:       {_fmt_p('prorated_salary_paise', 'prorated_salary')}\n"
            f"  Arrears / OT:          {_fmt_p('arrears_paise', 'arrears')}\n"
            f"  Leave Encashment:      {_fmt_p('leave_encashment_paise', 'leave_encashment')}\n"
            f"  Gratuity:              {_fmt_p('gratuity_paise', 'gratuity')}\n"
            f"  Approved Bonus:        {_fmt_p('bonus_paise', 'bonus')}\n"
            f"  Approved Incentives:   {_fmt_p('incentives_paise', 'incentives')}\n"
            f"  Pending Reimbursements:{_fmt_p('reimbursements_paise', 'reimbursements')}\n"
            f"  Notice Compensation:   {_fmt_p('notice_payout_paise', 'notice_payout')}\n"
            f"Gross Settlement:        Rs. {paise_to_rupees(int(getattr(settlement, 'gross_earnings_paise', 0) or br.get('gross_earnings_paise', 0))):,.2f}\n"
            f"-----------------------------------\n"
            f"DEDUCTIONS\n"
            f"  Notice Recovery:       {_fmt_p('notice_recovery_paise', 'notice_recovery')}\n"
            f"  Loans & Advances:      {_fmt_p('total_loan_recovery_paise', 'loan_recovery')}\n"
            f"  Asset Recovery:        {_fmt_p('asset_recovery_paise', 'asset_recovery')}\n"
            f"  Employee PF:           {_fmt_p('statutory_pf_paise', 'statutory_pf')}\n"
            f"  Employee ESI:          {_fmt_p('statutory_esi_paise', 'statutory_esi')}\n"
            f"  Professional Tax:      {_fmt_p('professional_tax_paise', 'professional_tax')}\n"
            f"  TDS:                   {_fmt_p('tds_paise', 'tds')}\n"
            f"  Other Deductions:      {_fmt_p('other_deductions_paise', 'other_deductions')}\n"
            f"Total Deductions:        Rs. {paise_to_rupees(int(getattr(settlement, 'total_deductions_paise', 0) or br.get('total_deductions_paise', 0))):,.2f}\n"
            f"-----------------------------------\n"
            f"Net Settlement Payable:  Rs. {paise_to_rupees(int(settlement.net_payable_paise or 0)):,.2f}\n"
            f"===================================\n"
        )
        report = br.get("statutory_history_review")
        if isinstance(report, dict):
            statement_text += "\nSTATUTORY HISTORY REVIEW (not remittance proof)\n"
            for line in report.get("lines", []):
                statement_text += (f"{line['component']}: observed prior paise={line['observed_history_paise']}; "
                    f"FnF estimate paise={line['fnf_estimate_paise']}; "
                    f"assessment delta paise={line['delta_paise']}; {line['status']}\n")
            statement_text += f"Missing history months: {report.get('missing_months', [])}\n"
        filename = f"FnF_Statement_{settlement.id}.txt"
        return statement_text.encode("utf-8"), filename
