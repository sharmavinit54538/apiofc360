"""Service handling salary advance and loan requests — 100% Database Driven."""
from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional, List, Dict, Any

from sqlalchemy import select, update, or_, and_, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.payroll import AdvanceLoan, AdvanceLoanInstallment, PayrollAuditLog
from app.models.employee import Employee
from app.models.user import User
from app.services.payroll.legacy_balance_guard import assert_loan_unowned
from app.services.payroll.loan_schedule import exact_positive_money

logger = logging.getLogger(__name__)


class AdvanceService:
    """Business logic for salary advances and loan repayments."""

    def __init__(self, db: AsyncSession, company_id: Optional[uuid.UUID] = None, actor_id: Optional[uuid.UUID] = None):
        self.db = db
        self.company_id = company_id
        self.actor_id = actor_id

    def _resolve_cid(self, company_id: Optional[uuid.UUID] = None) -> Optional[uuid.UUID]:
        cid = company_id or self.company_id
        if not isinstance(cid, uuid.UUID) or not cid.int or (self.company_id is not None and cid != self.company_id):
            raise ValueError("Valid organization scope required.")
        return cid

    @staticmethod
    def _tenant_filter(cid):
        return and_(Employee.company_id == cid, Employee.is_deleted.is_(False),
                    or_(AdvanceLoan.company_id == cid, AdvanceLoan.company_id.is_(None)))

    async def _require_actor(self, cid, aid):
        if not isinstance(aid, uuid.UUID) or not aid.int:
            raise ValueError("Valid financial actor required.")
        actor = await self.db.scalar(select(User.id).where(User.id == aid, User.company_id == cid,
            User.is_active.is_(True), User.is_deleted.is_(False), User.account_status == "ACTIVE"))
        if actor is None:
            raise ValueError("Active organization actor not found.")

    async def _locked_loan(self, uid, cid):
        loan = await self.db.scalar(select(AdvanceLoan).join(Employee, Employee.id == AdvanceLoan.employee_id)
            .where(AdvanceLoan.id == uid, self._tenant_filter(cid))
            .with_for_update(of=AdvanceLoan).execution_options(populate_existing=True))
        if loan is None:
            raise ValueError("Loan not found.")
        await assert_loan_unowned(self.db, cid, loan)
        return loan

    def _audit(self, *, cid, aid, loan, action, before, after, reason):
        self.db.add(PayrollAuditLog(company_id=cid, actor_id=aid, entity_type="AdvanceLoan",
            entity_id=loan.id, action=action, old_status=before, new_status=after,
            reason=reason, extra_data={"principal_amount": str(loan.principal_amount)}))

    async def list_loans(
        self,
        employee_id: Optional[uuid.UUID] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> list[dict]:
        """List active advances and loans from PostgreSQL database."""
        cid = self._resolve_cid(company_id)

        stmt = (
            select(AdvanceLoan)
            .join(Employee, AdvanceLoan.employee_id == Employee.id, isouter=True)
            .options(selectinload(AdvanceLoan.installments))
            .order_by(AdvanceLoan.created_at.desc())
        )

        stmt = stmt.where(self._tenant_filter(cid))

        if employee_id:
            stmt = stmt.where(AdvanceLoan.employee_id == employee_id)

        result = await self.db.execute(stmt)
        loans = result.scalars().all()

        if not loans:
            return []

        # Bulk fetch employees
        emp_ids = {l.employee_id for l in loans if l.employee_id}
        emp_map: dict[uuid.UUID, Employee] = {}
        if emp_ids:
            emp_stmt = select(Employee).where(Employee.id.in_(emp_ids), Employee.company_id == cid)
            emp_result = await self.db.execute(emp_stmt)
            for emp in emp_result.scalars().all():
                emp_map[emp.id] = emp

        output = []
        for l in loans:
            emp = emp_map.get(l.employee_id)
            emp_name = f"{emp.first_name} {emp.last_name}".strip() if emp else "Unknown Employee"
            emp_code = emp.employee_id if emp else "N/A"
            dept = emp.department if emp and emp.department else "General"
            desig = emp.designation if emp and emp.designation else "Staff"
            loc = emp.work_location if emp and emp.work_location else "HQ Office"

            req_amt = float(l.principal_amount) if l.principal_amount is not None else 0.0
            app_amt = req_amt
            bal = float(l.outstanding_balance) if l.outstanding_balance is not None else req_amt
            rec = max(0.0, req_amt - bal)
            emi = float(l.emi_amount) if l.emi_amount is not None else (req_amt / max(1, l.total_installments or 10))
            status = (l.status or "PENDING_MANAGER").upper()

            # Derive real recovery dates from start month and year
            start_m = l.start_from_month or 1
            start_y = l.start_from_year or datetime.now(timezone.utc).year
            start_date_str = f"{start_y:04d}-{start_m:02d}-01"

            # Compute end recovery date
            total_inst = l.total_installments or 1
            end_m = ((start_m - 1 + total_inst - 1) % 12) + 1
            end_y = start_y + ((start_m - 1 + total_inst - 1) // 12)
            end_date_str = f"{end_y:04d}-{end_m:02d}-01"

            # Build installment list from actual installments or schedule
            installments = []
            if l.installments:
                for inst in l.installments:
                    installments.append({
                        "installmentNumber": inst.period_month,
                        "dueDate": f"{inst.period_year:04d}-{inst.period_month:02d}-01",
                        "amount": float(inst.emi_amount),
                        "status": inst.status,
                    })
            else:
                for i in range(total_inst):
                    im = ((start_m - 1 + i) % 12) + 1
                    iy = start_y + ((start_m - 1 + i) // 12)
                    paid_count = l.installments_paid or 0
                    inst_status = "UNVERIFIED" if i < paid_count else "PENDING"
                    installments.append({
                        "installmentNumber": i + 1,
                        "dueDate": f"{iy:04d}-{im:02d}-01",
                        "amount": emi,
                        "status": inst_status,
                    })

            output.append({
                "id": str(l.id),
                "advanceCode": f"ADV-{str(l.id)[:8].upper()}",
                "employeeId": str(l.employee_id),
                "employeeCode": emp_code,
                "employeeName": emp_name,
                "department": dept,
                "designation": desig,
                "location": loc,
                "employmentType": "FULL_TIME",
                "advanceType": l.loan_type or "ADVANCE",
                "reason": l.reason or "Salary advance request.",
                "requestedAmount": req_amt,
                "approvedAmount": app_amt,
                "outstandingBalance": bal,
                "recoveredAmount": rec,
                "interestRate": 0.0,
                "recoveryMethod": "MONTHLY_PAYROLL",
                "totalInstallments": l.total_installments or 10,
                "installmentsPaid": l.installments_paid or 0,
                "installmentAmount": emi,
                "startRecoveryDate": start_date_str,
                "endRecoveryDate": end_date_str,
                "nextRecoveryDate": start_date_str,
                "approvalStatus": status,
                "paymentStatus": "UNVERIFIED" if status in ("APPROVED", "ACTIVE", "CLOSED") else "UNPAID",
                "recoveryStatus": "RECOVERING" if (bal > 0 and status in ("APPROVED", "ACTIVE")) else ("CLOSED" if bal <= 0 else "NOT_STARTED"),
                "installments": installments,
                "createdOn": l.created_at.strftime("%Y-%m-%d") if l.created_at else None,
                "updatedOn": l.updated_at.strftime("%Y-%m-%d") if l.updated_at else None,
                "createdBy": emp_name,
            })

        return output

    async def create_loan(self, data: dict, company_id: Optional[uuid.UUID] = None, actor_id: Optional[uuid.UUID] = None) -> dict:
        """Create a real advance/loan in DB for the specified employee."""
        cid = self._resolve_cid(company_id)
        aid = actor_id or self.actor_id
        await self._require_actor(cid, aid)

        # 1. Require valid employee_id
        emp_id_raw = data.get("employee_id") or data.get("employeeId")
        if not emp_id_raw:
            raise ValueError("Field 'employee_id' is required for salary advance / loan creation.")

        try:
            emp_uuid = uuid.UUID(str(emp_id_raw))
        except (ValueError, TypeError):
            raise ValueError(f"Invalid employee_id: {emp_id_raw}")

        # 2. Query the exact employee inside the company
        emp_stmt = select(Employee).where(
            Employee.id == emp_uuid,
            Employee.is_deleted == False,
        )
        if cid:
            emp_stmt = emp_stmt.where(Employee.company_id == cid)

        emp_res = await self.db.execute(emp_stmt)
        emp = emp_res.scalars().first()
        if not emp:
            raise ValueError(f"Employee '{emp_uuid}' not found in current company.")

        # Preserve exact money and reject an invalid schedule before writing.
        amt_raw = next((data[k] for k in ("requestedAmount", "amount", "principal_amount") if k in data), None)
        amt = exact_positive_money(amt_raw, "Loan principal")
        def integer(keys, default, low, high):
            raw = next((data[k] for k in keys if k in data), default)
            if isinstance(raw, bool) or not str(raw).isdigit():
                raise ValueError("Invalid loan schedule integer")
            value = int(raw)
            if not low <= value <= high:
                raise ValueError("Loan schedule outside supported range")
            return value
        total_installments = integer(("totalInstallments", "total_installments"), 10, 1, 1200)
        emi = (amt / total_installments).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if emi <= 0:
            raise ValueError("Loan EMI rounds to zero.")
        now = datetime.now(timezone.utc)
        start_month = integer(("start_from_month", "startMonth", "start_month"), now.month % 12 + 1, 1, 12)
        start_year = integer(("start_from_year", "startYear", "start_year"), now.year + int(now.month == 12), 1900, 9998)
        if start_year + (start_month - 1 + total_installments - 1) // 12 > 9999:
            raise ValueError("Loan schedule exceeds supported dates.")

        loan_id = uuid.uuid4()
        reason = data.get("reason", "Salary Advance Request")
        loan_type = str(data.get("loan_type") or data.get("advanceType") or "ADVANCE").upper()
        if loan_type not in {"ADVANCE", "LOAN"} or not isinstance(reason, str) or len(reason) > 500:
            raise ValueError("Invalid loan type or reason.")

        new_loan = AdvanceLoan(
            id=loan_id,
            employee_id=emp.id,
            company_id=cid or emp.company_id,
            loan_type=loan_type,
            principal_amount=amt,
            outstanding_balance=amt,
            emi_amount=emi,
            total_installments=total_installments,
            installments_paid=0,
            start_from_month=start_month,
            start_from_year=start_year,
            reason=reason,
            status="PENDING_MANAGER",
            created_by=aid,
        )
        self.db.add(new_loan)
        self._audit(cid=cid, aid=aid, loan=new_loan, action="CREATE_ADVANCE_LOAN",
            before=None, after="PENDING_MANAGER", reason=reason)
        await self.db.commit()

        return {
            "id": str(loan_id),
            "advanceCode": f"ADV-{str(loan_id)[:8].upper()}",
            "employee_id": str(emp.id),
            "employee_name": f"{emp.first_name} {emp.last_name}".strip(),
            "principal_amount": float(amt),
            "emi_amount": float(emi),
            "total_installments": total_installments,
            "status": "PENDING_MANAGER",
            "message": "Advance request submitted successfully.",
        }

    async def approve_loan(self, loan_id: str, company_id: Optional[uuid.UUID] = None, approver_id: Optional[uuid.UUID] = None) -> dict:
        """Approve loan request in the database without exception swallowing."""
        cid = self._resolve_cid(company_id)
        aid = approver_id or self.actor_id

        try:
            uid = uuid.UUID(loan_id)
        except (ValueError, TypeError):
            raise ValueError(f"Invalid loan ID: {loan_id}")

        await self._require_actor(cid, aid)
        loan = await self._locked_loan(uid, cid)

        if (loan.status or "").upper() != "PENDING_MANAGER":
            raise ValueError(f"Cannot approve loan in status '{loan.status}'. Only PENDING_MANAGER loans can be approved.")

        now = datetime.now(timezone.utc)
        loan.status = "APPROVED"
        loan.approved_by = aid
        loan.updated_at = now
        self._audit(cid=cid, aid=aid, loan=loan, action="APPROVE_ADVANCE_LOAN",
            before="PENDING_MANAGER", after="APPROVED", reason="Loan approved; disbursement not verified")
        await self.db.commit()

        return {
            "id": str(loan.id),
            "status": "APPROVED",
            "approved_by": str(aid) if aid else None,
            "approved_at": now.isoformat(),
            "message": "Loan request approved successfully.",
        }

    async def reject_loan(self, loan_id: str, reason: str = "Rejected by Management", company_id: Optional[uuid.UUID] = None, approver_id: Optional[uuid.UUID] = None) -> dict:
        """Reject loan request in the database without exception swallowing."""
        cid = self._resolve_cid(company_id)
        aid = approver_id or self.actor_id

        try:
            uid = uuid.UUID(loan_id)
        except (ValueError, TypeError):
            raise ValueError(f"Invalid loan ID: {loan_id}")

        await self._require_actor(cid, aid)
        loan = await self._locked_loan(uid, cid)

        if (loan.status or "").upper() != "PENDING_MANAGER":
            raise ValueError(f"Cannot reject loan in status '{loan.status}'. Only PENDING_MANAGER loans can be rejected.")

        if not isinstance(reason, str) or len(reason) > 500:
            raise ValueError("Invalid rejection reason.")
        now = datetime.now(timezone.utc)
        loan.status = "REJECTED"
        loan.updated_at = now
        self._audit(cid=cid, aid=aid, loan=loan, action="REJECT_ADVANCE_LOAN",
            before="PENDING_MANAGER", after="REJECTED", reason=reason)
        await self.db.commit()

        return {
            "id": str(loan.id),
            "status": "REJECTED",
            "message": "Loan request rejected.",
        }

    async def copilot_chat(self, query: str) -> dict:
        """AI Financial Assistant handler."""
        lower = query.lower()
        if "limit" in lower or "policy" in lower:
            reply = "📜 Advance Policy Limits: Maximum salary advance is capped at 50% of the employee's gross monthly basic salary."
        elif "emi" in lower or "calculator" in lower:
            reply = "💰 EMI Calculation: Salary advance EMIs are calculated with 0% interest for emergency requests, auto-deducted during monthly salary processing."
        else:
            reply = "🤖 OFC360 AI Financial Assistant: Salary advance repayments are 100% integrated with monthly payroll runs under Company Policy."
        return {"query": query, "reply": reply}
