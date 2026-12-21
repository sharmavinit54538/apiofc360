"""Service for Cheque and Cash Salary Payments with maker-checker, idempotency & balance safety."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import desc, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.permissions import enforce_maker_checker
from app.models.employee import Employee
from app.models.payroll import PayrollRun, Payslip, StatutoryComplianceConfig
from app.models.payroll_models import (
    CompanyBankAccount,
    PaymentBatch,
    PaymentBatchItem,
    PayrollCashPayment,
    PayrollChequePayment,
    PayrollRunEmployee,
)
from app.services.payroll.audit_service import PayrollAuditService


PAYABLE_RUN_STATUSES = ("FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID")


class ChequeCashPaymentService:
    """Manages individual and batch-linked Cheque and Cash salary disbursements."""

    @staticmethod
    async def _lock_run_and_employee_balance(
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        payroll_run_id: uuid.UUID,
        employee_id: uuid.UUID,
    ) -> tuple[PayrollRun, PayrollRunEmployee, Optional[Payslip], int]:
        run = (
            await session.execute(
                select(PayrollRun)
                .where(PayrollRun.id == payroll_run_id, PayrollRun.company_id == company_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not run:
            raise HTTPException(status_code=404, detail="Payroll run not found.")
        if str(run.status or "").upper() not in PAYABLE_RUN_STATUSES or not run.is_locked:
            raise HTTPException(
                status_code=409,
                detail=f"Payroll run in status '{run.status}' is not eligible for salary payments.",
            )

        re_row = (
            await session.execute(
                select(PayrollRunEmployee)
                .where(
                    PayrollRunEmployee.run_id == payroll_run_id,
                    PayrollRunEmployee.employee_id == employee_id,
                    PayrollRunEmployee.company_id == company_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not re_row:
            raise HTTPException(status_code=404, detail="Employee is not part of this payroll run.")

        payslip = (
            await session.execute(
                select(Payslip).where(
                    Payslip.payroll_run_id == payroll_run_id,
                    Payslip.employee_id == employee_id,
                    Payslip.company_id == company_id,
                )
            )
        ).scalar_one_or_none()

        # Sum all settled or committed non-cancelled disbursements across Online Batches, Cheques & Cash
        batch_committed = int(
            (
                await session.execute(
                    select(func.coalesce(func.sum(PaymentBatchItem.amount_paise), 0))
                    .join(PaymentBatch, PaymentBatchItem.batch_id == PaymentBatch.id)
                    .where(
                        PaymentBatch.company_id == company_id,
                        PaymentBatch.run_id == payroll_run_id,
                        PaymentBatch.status.notin_(("CANCELLED", "REJECTED")),
                        PaymentBatchItem.employee_id == employee_id,
                        PaymentBatchItem.status.in_(("PENDING", "RELEASED", "PROCESSING", "PAID", "SUCCESS")),
                    )
                )
            ).scalar()
            or 0
        )
        cheque_committed = int(
            (
                await session.execute(
                    select(func.coalesce(func.sum(PayrollChequePayment.amount_paise), 0)).where(
                        PayrollChequePayment.company_id == company_id,
                        PayrollChequePayment.payroll_run_id == payroll_run_id,
                        PayrollChequePayment.employee_id == employee_id,
                        PayrollChequePayment.status.in_(("DRAFT", "PENDING_APPROVAL", "APPROVED", "ISSUED", "CLEARED")),
                    )
                )
            ).scalar()
            or 0
        )
        cash_committed = int(
            (
                await session.execute(
                    select(func.coalesce(func.sum(PayrollCashPayment.amount_paise), 0)).where(
                        PayrollCashPayment.company_id == company_id,
                        PayrollCashPayment.payroll_run_id == payroll_run_id,
                        PayrollCashPayment.employee_id == employee_id,
                        PayrollCashPayment.status.in_(("DRAFT", "PENDING_APPROVAL", "APPROVED", "PAID", "ACKNOWLEDGED", "RECONCILED")),
                    )
                )
            ).scalar()
            or 0
        )
        remaining_paise = max(0, int(re_row.net_pay_paise or 0) - (batch_committed + cheque_committed + cash_committed))
        return run, re_row, payslip, remaining_paise

    @staticmethod
    async def _sync_payslip_and_run_settlement(
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        payroll_run_id: uuid.UUID,
        employee_id: uuid.UUID,
        payment_mode: str,
        payment_reference: Optional[str],
        payment_date: Optional[date],
    ) -> None:
        re_row = (
            await session.execute(
                select(PayrollRunEmployee).where(
                    PayrollRunEmployee.run_id == payroll_run_id,
                    PayrollRunEmployee.employee_id == employee_id,
                    PayrollRunEmployee.company_id == company_id,
                )
            )
        ).scalar_one_or_none()
        payslip = (
            await session.execute(
                select(Payslip).where(
                    Payslip.payroll_run_id == payroll_run_id,
                    Payslip.employee_id == employee_id,
                    Payslip.company_id == company_id,
                )
            )
        ).scalar_one_or_none()
        if not re_row or not payslip:
            return

        settled_batch = int(
            (
                await session.execute(
                    select(func.coalesce(func.sum(PaymentBatchItem.amount_paise), 0))
                    .join(PaymentBatch, PaymentBatchItem.batch_id == PaymentBatch.id)
                    .where(
                        PaymentBatch.company_id == company_id,
                        PaymentBatch.run_id == payroll_run_id,
                        PaymentBatchItem.employee_id == employee_id,
                        PaymentBatchItem.status.in_(("PAID", "SUCCESS")),
                    )
                )
            ).scalar()
            or 0
        )
        settled_cheque = int(
            (
                await session.execute(
                    select(func.coalesce(func.sum(PayrollChequePayment.amount_paise), 0)).where(
                        PayrollChequePayment.company_id == company_id,
                        PayrollChequePayment.payroll_run_id == payroll_run_id,
                        PayrollChequePayment.employee_id == employee_id,
                        PayrollChequePayment.status == "CLEARED",
                    )
                )
            ).scalar()
            or 0
        )
        settled_cash = int(
            (
                await session.execute(
                    select(func.coalesce(func.sum(PayrollCashPayment.amount_paise), 0)).where(
                        PayrollCashPayment.company_id == company_id,
                        PayrollCashPayment.payroll_run_id == payroll_run_id,
                        PayrollCashPayment.employee_id == employee_id,
                        PayrollCashPayment.status.in_(("PAID", "ACKNOWLEDGED", "RECONCILED")),
                    )
                )
            ).scalar()
            or 0
        )
        total_settled = settled_batch + settled_cheque + settled_cash
        if total_settled >= int(re_row.net_pay_paise or 0):
            payslip.payment_status = "PAID"
            payslip.payment_mode = payment_mode
            payslip.payment_reference = payment_reference
            payslip.payment_date = payment_date or date.today()
        elif total_settled > 0:
            payslip.payment_status = "PARTIALLY_PAID"
            payslip.payment_mode = payment_mode
            payslip.payment_reference = payment_reference

        run = await session.get(PayrollRun, payroll_run_id)
        if run:
            all_slips = (
                await session.execute(select(Payslip).where(Payslip.payroll_run_id == payroll_run_id))
            ).scalars().all()
            if all_slips and all(str(s.payment_status or "").upper() == "PAID" for s in all_slips):
                run.status = "PAID"
            elif any(str(s.payment_status or "").upper() in ("PAID", "PARTIALLY_PAID") for s in all_slips):
                run.status = "PARTIALLY_PAID"

    # ── CHEQUE WORKFLOW ──────────────────────────────────────────────────────

    @classmethod
    async def create_cheque_payment(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        employee_id: uuid.UUID,
        payroll_run_id: uuid.UUID,
        company_bank_account_id: uuid.UUID,
        amount_paise: int,
        cheque_number: str,
        cheque_date: date,
        remarks: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
    ) -> PayrollChequePayment:
        if idempotency_key:
            existing_idem = (
                await session.execute(
                    select(PayrollChequePayment).where(
                        PayrollChequePayment.company_id == company_id,
                        PayrollChequePayment.idempotency_key == idempotency_key,
                    )
                )
            ).scalar_one_or_none()
            if existing_idem is not None:
                return existing_idem

        if int(amount_paise) <= 0:
            raise HTTPException(status_code=422, detail="Cheque payment amount must be positive.")
        clean_cheque_no = cheque_number.strip()
        if not clean_cheque_no:
            raise HTTPException(status_code=422, detail="cheque_number is required.")

        bank_acc = (
            await session.execute(
                select(CompanyBankAccount).where(
                    CompanyBankAccount.id == company_bank_account_id,
                    CompanyBankAccount.company_id == company_id,
                    CompanyBankAccount.is_active == True,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        if not bank_acc:
            raise HTTPException(status_code=404, detail="Active company bank account not found.")

        dup_cheque = (
            await session.execute(
                select(PayrollChequePayment.id).where(
                    PayrollChequePayment.company_id == company_id,
                    PayrollChequePayment.company_bank_account_id == company_bank_account_id,
                    PayrollChequePayment.cheque_number == clean_cheque_no,
                    PayrollChequePayment.status != "CANCELLED",
                ).limit(1)
            )
        ).scalar_one_or_none()
        if dup_cheque is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Cheque number '{clean_cheque_no}' is already assigned to another active payment for this bank account.",
            )

        _run, _re_row, payslip, remaining_paise = await cls._lock_run_and_employee_balance(
            session, company_id=company_id, payroll_run_id=payroll_run_id, employee_id=employee_id
        )
        if int(amount_paise) > remaining_paise:
            raise HTTPException(
                status_code=409,
                detail=f"Cheque amount ({amount_paise} paise) exceeds outstanding payable balance ({remaining_paise} paise).",
            )

        rec = PayrollChequePayment(
            id=uuid.uuid4(),
            company_id=company_id,
            employee_id=employee_id,
            payroll_run_id=payroll_run_id,
            payslip_id=payslip.id if payslip else None,
            company_bank_account_id=company_bank_account_id,
            amount_paise=int(amount_paise),
            cheque_number=clean_cheque_no,
            cheque_date=cheque_date,
            remarks=remarks,
            status="DRAFT",
            idempotency_key=idempotency_key,
            created_by=actor_id,
        )
        session.add(rec)
        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollChequePayment",
            entity_id=rec.id,
            action="CREATE",
            company_id=company_id,
            actor_id=actor_id,
            actor_role=actor_role,
            after_status="DRAFT",
            reason=remarks or f"Created cheque payment #{clean_cheque_no}",
        )
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise HTTPException(status_code=409, detail="Duplicate cheque number or idempotency conflict.") from exc
        await session.refresh(rec)
        return rec

    @classmethod
    async def list_cheque_payments(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        payroll_run_id: Optional[uuid.UUID] = None,
        employee_id: Optional[uuid.UUID] = None,
        status_filter: Optional[str] = None,
    ) -> list[PayrollChequePayment]:
        stmt = select(PayrollChequePayment).where(PayrollChequePayment.company_id == company_id)
        if payroll_run_id:
            stmt = stmt.where(PayrollChequePayment.payroll_run_id == payroll_run_id)
        if employee_id:
            stmt = stmt.where(PayrollChequePayment.employee_id == employee_id)
        if status_filter:
            stmt = stmt.where(PayrollChequePayment.status == status_filter.upper())
        stmt = stmt.order_by(desc(PayrollChequePayment.created_at))
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def _get_cheque(
        cls, session: AsyncSession, *, company_id: uuid.UUID, payment_id: uuid.UUID, lock: bool = True
    ) -> PayrollChequePayment:
        stmt = select(PayrollChequePayment).where(
            PayrollChequePayment.id == payment_id,
            PayrollChequePayment.company_id == company_id,
        )
        if lock:
            stmt = stmt.with_for_update()
        rec = (await session.execute(stmt)).scalar_one_or_none()
        if not rec:
            raise HTTPException(status_code=404, detail="Cheque payment not found.")
        return rec

    @classmethod
    async def transition_cheque(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        payment_id: uuid.UUID,
        action: str,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
        payload: Optional[dict[str, Any]] = None,
    ) -> PayrollChequePayment:
        payload = payload or {}
        rec = await cls._get_cheque(session, company_id=company_id, payment_id=payment_id, lock=True)
        old_status = rec.status
        now = datetime.now(timezone.utc)

        if action == "SUBMIT_APPROVAL":
            if old_status != "DRAFT":
                raise HTTPException(status_code=409, detail=f"Cannot submit cheque in '{old_status}' status.")
            rec.status = "PENDING_APPROVAL"
        elif action == "APPROVE":
            if old_status not in ("DRAFT", "PENDING_APPROVAL"):
                raise HTTPException(status_code=409, detail=f"Cannot approve cheque in '{old_status}' status.")
            await enforce_maker_checker(
                session,
                entity_type="PayrollChequePayment",
                entity_id=rec.id,
                company_id=company_id,
                maker_ids=[rec.created_by] if rec.created_by else [],
                approver_id=actor_id,
                actor_role=actor_role,
                action="APPROVE",
                before_status=old_status,
            )
            rec.status = "APPROVED"
            rec.approved_by = actor_id
            rec.approved_at = now
        elif action == "ISSUE":
            if old_status != "APPROVED":
                raise HTTPException(status_code=409, detail="Cheque must be APPROVED before issuing.")
            rec.status = "ISSUED"
            rec.issued_by = actor_id
            rec.issued_at = now
            rec.issue_date = payload.get("issue_date") or date.today()
            if payload.get("payment_reference"):
                rec.payment_reference = str(payload["payment_reference"]).strip()
        elif action == "CLEAR":
            if old_status != "ISSUED":
                raise HTTPException(status_code=409, detail="Cheque must be ISSUED before bank clearance.")
            rec.status = "CLEARED"
            rec.cleared_by = actor_id
            rec.cleared_at = now
            rec.clearance_date = payload.get("clearance_date") or date.today()
            if payload.get("payment_reference"):
                rec.payment_reference = str(payload["payment_reference"]).strip()
            await cls._sync_payslip_and_run_settlement(
                session,
                company_id=company_id,
                payroll_run_id=rec.payroll_run_id,
                employee_id=rec.employee_id,
                payment_mode="CHEQUE",
                payment_reference=rec.payment_reference or rec.cheque_number,
                payment_date=rec.clearance_date,
            )
        elif action == "BOUNCE":
            if old_status != "ISSUED":
                raise HTTPException(status_code=409, detail="Only ISSUED cheques can be marked BOUNCED.")
            bounce_reason = str(payload.get("bounce_reason") or "").strip()
            if len(bounce_reason) < 3:
                raise HTTPException(status_code=422, detail="bounce_reason is required.")
            rec.status = "BOUNCED"
            rec.bounce_reason = bounce_reason
            rec.bounced_by = actor_id
            rec.bounced_at = now
        elif action == "CANCEL":
            if old_status in ("CLEARED", "CANCELLED"):
                raise HTTPException(status_code=409, detail=f"Cheque in '{old_status}' status cannot be cancelled.")
            rec.status = "CANCELLED"
            rec.cancelled_by = actor_id
            rec.cancelled_at = now
            if payload.get("remarks"):
                rec.remarks = str(payload["remarks"])
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported cheque action '{action}'.")

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollChequePayment",
            entity_id=rec.id,
            action=action,
            company_id=company_id,
            actor_id=actor_id,
            actor_role=actor_role,
            before_status=old_status,
            after_status=rec.status,
            reason=str(payload.get("bounce_reason") or payload.get("remarks") or action),
        )
        await session.commit()
        await session.refresh(rec)
        return rec

    # ── CASH WORKFLOW ────────────────────────────────────────────────────────

    @classmethod
    async def create_cash_payment(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        employee_id: uuid.UUID,
        payroll_run_id: uuid.UUID,
        amount_paise: int,
        cash_voucher_number: str,
        payment_date: Optional[date] = None,
        remarks: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
    ) -> PayrollCashPayment:
        if idempotency_key:
            existing_idem = (
                await session.execute(
                    select(PayrollCashPayment).where(
                        PayrollCashPayment.company_id == company_id,
                        PayrollCashPayment.idempotency_key == idempotency_key,
                    )
                )
            ).scalar_one_or_none()
            if existing_idem is not None:
                return existing_idem

        if int(amount_paise) <= 0:
            raise HTTPException(status_code=422, detail="Cash payment amount must be positive.")
        clean_voucher = cash_voucher_number.strip()
        if not clean_voucher:
            raise HTTPException(status_code=422, detail="cash_voucher_number is required.")

        dup_v = (
            await session.execute(
                select(PayrollCashPayment.id).where(
                    PayrollCashPayment.company_id == company_id,
                    PayrollCashPayment.cash_voucher_number == clean_voucher,
                ).limit(1)
            )
        ).scalar_one_or_none()
        if dup_v is not None:
            raise HTTPException(status_code=409, detail=f"Cash voucher '{clean_voucher}' already exists.")

        _run, _re_row, payslip, remaining_paise = await cls._lock_run_and_employee_balance(
            session, company_id=company_id, payroll_run_id=payroll_run_id, employee_id=employee_id
        )
        if int(amount_paise) > remaining_paise:
            raise HTTPException(
                status_code=409,
                detail=f"Cash payment ({amount_paise} paise) exceeds outstanding payable balance ({remaining_paise} paise).",
            )

        # Configurable cash payment compliance warning (never an unconditional Rs. 10,000 hard ban)
        cfg = (
            await session.execute(
                select(StatutoryComplianceConfig).where(
                    StatutoryComplianceConfig.company_id == company_id,
                    StatutoryComplianceConfig.is_active == True,  # noqa: E712
                )
            )
        ).scalars().first()
        threshold_paise = int(getattr(cfg, "cash_payment_warning_threshold_paise", 1000000) or 1000000)
        warnings: list[dict[str, Any]] = []
        if threshold_paise > 0 and int(amount_paise) > threshold_paise:
            warnings.append({
                "code": "CASH_DISBURSEMENT_THRESHOLD_ADVISORY",
                "severity": "WARNING",
                "threshold_paise": threshold_paise,
                "amount_paise": int(amount_paise),
                "message": (
                    f"Cash disbursement (₹{amount_paise / 100:,.2f}) exceeds configured threshold (₹{threshold_paise / 100:,.2f}). "
                    "Review Income Tax Act Section 40A(3) business expense disallowance rules and verified company cash-payout policy before disbursement."
                ),
            })

        rec = PayrollCashPayment(
            id=uuid.uuid4(),
            company_id=company_id,
            employee_id=employee_id,
            payroll_run_id=payroll_run_id,
            payslip_id=payslip.id if payslip else None,
            amount_paise=int(amount_paise),
            cash_voucher_number=clean_voucher,
            payment_date=payment_date or date.today(),
            compliance_warnings=warnings or None,
            remarks=remarks,
            status="DRAFT",
            idempotency_key=idempotency_key,
            created_by=actor_id,
        )
        session.add(rec)
        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollCashPayment",
            entity_id=rec.id,
            action="CREATE",
            company_id=company_id,
            actor_id=actor_id,
            actor_role=actor_role,
            after_status="DRAFT",
            reason=remarks or f"Created cash voucher {clean_voucher}",
            extra_data={"warnings_count": len(warnings)},
        )
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise HTTPException(status_code=409, detail="Duplicate cash voucher number or idempotency conflict.") from exc
        await session.refresh(rec)
        return rec

    @classmethod
    async def list_cash_payments(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        payroll_run_id: Optional[uuid.UUID] = None,
        employee_id: Optional[uuid.UUID] = None,
        status_filter: Optional[str] = None,
    ) -> list[PayrollCashPayment]:
        stmt = select(PayrollCashPayment).where(PayrollCashPayment.company_id == company_id)
        if payroll_run_id:
            stmt = stmt.where(PayrollCashPayment.payroll_run_id == payroll_run_id)
        if employee_id:
            stmt = stmt.where(PayrollCashPayment.employee_id == employee_id)
        if status_filter:
            stmt = stmt.where(PayrollCashPayment.status == status_filter.upper())
        stmt = stmt.order_by(desc(PayrollCashPayment.created_at))
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def _get_cash(
        cls, session: AsyncSession, *, company_id: uuid.UUID, payment_id: uuid.UUID, lock: bool = True
    ) -> PayrollCashPayment:
        stmt = select(PayrollCashPayment).where(
            PayrollCashPayment.id == payment_id,
            PayrollCashPayment.company_id == company_id,
        )
        if lock:
            stmt = stmt.with_for_update()
        rec = (await session.execute(stmt)).scalar_one_or_none()
        if not rec:
            raise HTTPException(status_code=404, detail="Cash payment not found.")
        return rec

    @classmethod
    async def transition_cash(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        payment_id: uuid.UUID,
        action: str,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
        payload: Optional[dict[str, Any]] = None,
    ) -> PayrollCashPayment:
        payload = payload or {}
        rec = await cls._get_cash(session, company_id=company_id, payment_id=payment_id, lock=True)
        old_status = rec.status
        now = datetime.now(timezone.utc)

        if action == "SUBMIT_APPROVAL":
            if old_status != "DRAFT":
                raise HTTPException(status_code=409, detail=f"Cannot submit cash voucher in '{old_status}' status.")
            rec.status = "PENDING_APPROVAL"
        elif action == "APPROVE":
            if old_status not in ("DRAFT", "PENDING_APPROVAL"):
                raise HTTPException(status_code=409, detail=f"Cannot approve cash voucher in '{old_status}' status.")
            await enforce_maker_checker(
                session,
                entity_type="PayrollCashPayment",
                entity_id=rec.id,
                company_id=company_id,
                maker_ids=[rec.created_by] if rec.created_by else [],
                approver_id=actor_id,
                actor_role=actor_role,
                action="APPROVE",
                before_status=old_status,
            )
            rec.status = "APPROVED"
            rec.approved_by = actor_id
            rec.approved_at = now
        elif action == "PAY":
            if old_status != "APPROVED":
                raise HTTPException(status_code=409, detail="Cash voucher must be APPROVED before disbursement.")
            rec.status = "PAID"
            rec.paid_by = actor_id
            rec.paid_at = now
            rec.payment_date = payload.get("payment_date") or rec.payment_date or date.today()
            if payload.get("received_by"):
                rec.received_by = str(payload["received_by"]).strip()
            if payload.get("receipt_attachment"):
                rec.receipt_attachment = str(payload["receipt_attachment"]).strip()
            await cls._sync_payslip_and_run_settlement(
                session,
                company_id=company_id,
                payroll_run_id=rec.payroll_run_id,
                employee_id=rec.employee_id,
                payment_mode="CASH",
                payment_reference=rec.cash_voucher_number,
                payment_date=rec.payment_date,
            )
        elif action == "ACKNOWLEDGE":
            if old_status != "PAID":
                raise HTTPException(status_code=409, detail="Cash voucher must be PAID before acknowledgment.")
            rec.status = "ACKNOWLEDGED"
            rec.employee_acknowledgment = True
            rec.acknowledged_by = actor_id
            rec.acknowledged_at = now
            if payload.get("received_by"):
                rec.received_by = str(payload["received_by"]).strip()
        elif action == "RECONCILE":
            if old_status not in ("PAID", "ACKNOWLEDGED"):
                raise HTTPException(status_code=409, detail="Cash voucher must be PAID or ACKNOWLEDGED before reconciliation.")
            rec.status = "RECONCILED"
            rec.reconciled_by = actor_id
            rec.reconciled_at = now
        elif action == "CANCEL":
            if old_status in ("PAID", "ACKNOWLEDGED", "RECONCILED", "CANCELLED"):
                raise HTTPException(status_code=409, detail=f"Cash voucher in '{old_status}' status cannot be cancelled.")
            rec.status = "CANCELLED"
            rec.cancelled_by = actor_id
            rec.cancelled_at = now
            if payload.get("remarks"):
                rec.remarks = str(payload["remarks"])
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported cash action '{action}'.")

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollCashPayment",
            entity_id=rec.id,
            action=action,
            company_id=company_id,
            actor_id=actor_id,
            actor_role=actor_role,
            before_status=old_status,
            after_status=rec.status,
            reason=str(payload.get("remarks") or action),
        )
        await session.commit()
        await session.refresh(rec)
        return rec
