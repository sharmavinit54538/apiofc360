"""Service for Variable Inputs (bonuses, overtime, LOP, reimbursements)."""

from __future__ import annotations

import csv
import io
import json
import logging
import uuid
from datetime import datetime
from typing import Any, List, Optional

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis_client import redis_client
from app.models.employee import Employee
from app.models.payroll import PayrollRun
from app.models.payroll_models import PayrollPeriod, VariableInput
from app.schemas.payroll_v2.variable_inputs import VariableInputCreateRequest
from app.services.payroll.attendance_integration_service import _table_available
from app.services.payroll.audit_service import PayrollAuditService
from app.services.payroll.money import as_decimal

logger = logging.getLogger(__name__)


class VariableInputService:
    """Business logic for variable compensation inputs."""

    PREVIEW_PREFIX = "payroll:var_preview:"

    @classmethod
    async def _assert_period_editable(
        cls,
        session: AsyncSession,
        period_id: Optional[uuid.UUID],
        company_id: Optional[uuid.UUID],
    ) -> None:
        if period_id is None:
            return
        if await _table_available(session, "payroll_periods"):
            p_row = (
                await session.execute(select(PayrollPeriod).where(PayrollPeriod.id == period_id))
            ).scalar_one_or_none()
            if p_row is not None:
                if company_id is not None and p_row.company_id != company_id:
                    raise HTTPException(status_code=404, detail="Payroll period not found.")
                if bool(getattr(p_row, "is_locked", False)) or str(getattr(p_row, "status", "")).upper() in {"CLOSED", "VOID"}:
                    raise HTTPException(
                        status_code=409,
                        detail="Payroll period is locked or closed; variable inputs cannot be modified.",
                    )
        if await _table_available(session, "payroll_runs"):
            run_q = select(PayrollRun.id).where(
                PayrollRun.period_id == period_id,
                PayrollRun.status.in_(("FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID")),
            )
            if company_id is not None:
                run_q = run_q.where(PayrollRun.company_id == company_id)
            locked_run_id = (await session.execute(run_q.limit(1))).scalar_one_or_none()
            if locked_run_id is not None:
                raise HTTPException(
                    status_code=409,
                    detail="Variable inputs cannot be modified after payroll run finalization.",
                )

    @classmethod
    async def get_input(cls, session: AsyncSession, input_id: uuid.UUID, company_id: uuid.UUID) -> VariableInput:
        stmt = select(VariableInput).join(Employee, VariableInput.employee_id == Employee.id).where(
            VariableInput.id == input_id, VariableInput.company_id == company_id, Employee.company_id == company_id,
        )
        res = await session.execute(stmt)
        item = res.scalar_one_or_none()
        if not item:
            raise HTTPException(status_code=404, detail=f"Variable input '{input_id}' not found.")
        return item

    @classmethod
    async def list_inputs(
        cls,
        session: AsyncSession,
        period_id: Optional[str] = None,
        type_filter: Optional[str] = None,
        input_type: Optional[str] = None,
        status_filter: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        limit: int = 20,
        company_id: Optional[uuid.UUID] = None,
    ) -> dict[str, Any]:
        stmt = (
            select(VariableInput)
            .join(Employee, VariableInput.employee_id == Employee.id)
        )
        if company_id:
            stmt = stmt.where(VariableInput.company_id == company_id, Employee.company_id == company_id)
        if period_id:
            try:
                p_uuid = period_id if isinstance(period_id, uuid.UUID) else uuid.UUID(str(period_id))
                stmt = stmt.where(VariableInput.period_id == p_uuid)
            except (ValueError, TypeError):
                pass
        # Accept both type_filter and input_type for backward compatibility
        effective_type_filter = type_filter or input_type
        if effective_type_filter:
            stmt = stmt.where(VariableInput.type == effective_type_filter.lower())
        if status_filter:
            stmt = stmt.where(VariableInput.status == status_filter.upper())
        if search:
            stmt = stmt.where(
                or_(
                    VariableInput.description.ilike(f"%{search}%"),
                    Employee.first_name.ilike(f"%{search}%"),
                    Employee.last_name.ilike(f"%{search}%"),
                )
            )

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await session.execute(count_stmt)).scalar() or 0

        offset = max(0, (page - 1) * limit)
        stmt = stmt.order_by(desc(VariableInput.created_at)).offset(offset).limit(limit)
        items = (await session.execute(stmt)).scalars().all()

        return {
            "items": items,
            "total": total,
            "page": page,
            "limit": limit,
        }

    @classmethod
    async def create_input(
        cls,
        session: AsyncSession,
        payload: VariableInputCreateRequest,
        company_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> VariableInput:
        emp_id = uuid.UUID(payload.employee_id)
        p_id = uuid.UUID(payload.period_id) if payload.period_id else None

        # Validate the employee exists.  The period is a *soft* reference: variable
        # pay is often captured before the payroll period has been opened, so a
        # period id that does not resolve yet is recorded as-is (and logged) rather
        # than failing the request with a foreign-key error.
        emp_exists = (
            await session.execute(select(Employee).where(Employee.id == emp_id))
        ).scalar_one_or_none()
        if not emp_exists:
            raise HTTPException(status_code=404, detail="Employee not found.")
        if company_id is None or emp_exists.company_id != company_id:
            raise HTTPException(status_code=404, detail="Employee not found.")

        target_company_id = company_id or emp_exists.company_id

        if p_id is not None:
            await cls._assert_period_editable(session, p_id, target_company_id)
            period_owner = (
                await session.execute(select(PayrollPeriod.company_id).where(PayrollPeriod.id == p_id))
            ).scalar_one_or_none()
            if period_owner is not None and period_owner != company_id:
                raise HTTPException(status_code=404, detail="Payroll period not found.")
            if period_owner is None:
                logger.warning(
                    "Variable input %s recorded against payroll period %s which does not exist yet.",
                    payload.type,
                    p_id,
                )

        if int(payload.amount_paise or 0) <= 0:
            raise HTTPException(status_code=422, detail="Variable input amount_paise must be positive.")

        src_ref = getattr(payload, "source_reference", None)
        if src_ref:
            dup_ref = (
                await session.execute(
                    select(VariableInput.id).where(
                        VariableInput.company_id == target_company_id,
                        VariableInput.source_reference == src_ref.strip(),
                        VariableInput.status != "CANCELLED",
                    ).limit(1)
                )
            ).scalar_one_or_none()
            if dup_ref is not None:
                raise HTTPException(status_code=409, detail=f"Duplicate source_reference '{src_ref}' already exists.")

        comp_id_raw = getattr(payload, "pay_component_id", None)
        comp_uuid = uuid.UUID(str(comp_id_raw)) if comp_id_raw else None

        var_input = VariableInput(
            id=uuid.uuid4(),
            employee_id=emp_id,
            period_id=p_id,
            company_id=target_company_id,
            type=payload.type,
            amount_paise=payload.amount_paise,
            units=payload.units,
            rate_per_unit_paise=payload.rate_per_unit_paise,
            description=payload.description,
            source_reference=src_ref.strip() if src_ref else None,
            pay_component_id=comp_uuid,
            effective_date=getattr(payload, "effective_date", None),
            status="PENDING",
        )
        session.add(var_input)
        await session.commit()
        await session.refresh(var_input)

        await PayrollAuditService.log_event(
            session=session,
            entity_type="VariableInput",
            entity_id=var_input.id,
            action="CREATE",
            company_id=target_company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=None,
            after_status="PENDING",
            reason=f"Created {payload.type} variable input",
        )
        return var_input

    @classmethod
    async def approve_input(
        cls,
        session: AsyncSession,
        input_id: uuid.UUID,
        company_id: uuid.UUID,
        remarks: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> VariableInput:
        item = await cls.get_input(session, input_id, company_id)
        if getattr(item, "is_locked", False):
            raise HTTPException(status_code=409, detail="Locked variable inputs cannot be modified.")
        await cls._assert_period_editable(session, item.period_id, company_id)
        old_status = str(item.status or "").upper()
        if old_status == "CANCELLED":
            raise HTTPException(status_code=409, detail="Cancelled variable inputs cannot be approved.")
        item.status = "APPROVED"
        item.approved_by = user_id
        item.approved_at = datetime.now()
        item.remarks = remarks

        await PayrollAuditService.log_event(
            session=session,
            entity_type="VariableInput",
            entity_id=item.id,
            action="APPROVE",
            company_id=item.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="APPROVED",
            reason=remarks or "Approved variable input",
        )
        await session.commit()
        await session.refresh(item)
        return item

    @classmethod
    async def reject_input(
        cls,
        session: AsyncSession,
        input_id: uuid.UUID,
        company_id: uuid.UUID,
        reason: str,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> VariableInput:
        item = await cls.get_input(session, input_id, company_id)
        if getattr(item, "is_locked", False):
            raise HTTPException(status_code=409, detail="Locked variable inputs cannot be modified.")
        await cls._assert_period_editable(session, item.period_id, company_id)
        old_status = str(item.status or "").upper()
        if old_status == "CANCELLED":
            raise HTTPException(status_code=409, detail="Cancelled variable inputs cannot be rejected.")
        item.status = "REJECTED"
        item.rejected_by = user_id
        item.rejected_at = datetime.now()
        item.rejection_reason = reason

        await PayrollAuditService.log_event(
            session=session,
            entity_type="VariableInput",
            entity_id=item.id,
            action="REJECT",
            company_id=item.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="REJECTED",
            reason=reason,
        )
        await session.commit()
        await session.refresh(item)
        return item

    @classmethod
    async def cancel_input(
        cls,
        session: AsyncSession,
        input_id: uuid.UUID,
        company_id: uuid.UUID,
        reason: str = "Cancelled before payroll finalization",
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> VariableInput:
        item = await cls.get_input(session, input_id, company_id)
        if getattr(item, "is_locked", False):
            raise HTTPException(status_code=409, detail="Locked variable inputs cannot be cancelled.")
        await cls._assert_period_editable(session, item.period_id, company_id)
        old_status = str(item.status or "").upper()
        item.status = "CANCELLED"
        item.rejection_reason = reason

        await PayrollAuditService.log_event(
            session=session,
            entity_type="VariableInput",
            entity_id=item.id,
            action="CANCEL",
            company_id=item.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="CANCELLED",
            reason=reason,
        )
        await session.commit()
        await session.refresh(item)
        return item

    @classmethod
    async def update_input(
        cls,
        session: AsyncSession,
        input_id: uuid.UUID,
        company_id: uuid.UUID,
        payload: dict[str, Any],
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> VariableInput:
        item = await cls.get_input(session, input_id, company_id)
        if getattr(item, "is_locked", False):
            raise HTTPException(status_code=409, detail="Locked variable inputs cannot be updated.")
        if str(item.status or "").upper() == "CANCELLED":
            raise HTTPException(status_code=409, detail="Cancelled variable inputs cannot be updated.")
        await cls._assert_period_editable(session, item.period_id, company_id)

        old_status = str(item.status or "").upper()
        if "amount_paise" in payload and payload["amount_paise"] is not None:
            if int(payload["amount_paise"]) <= 0:
                raise HTTPException(status_code=422, detail="Variable input amount_paise must be positive.")
            item.amount_paise = int(payload["amount_paise"])
        if "type" in payload and payload["type"] is not None:
            item.type = str(payload["type"]).lower().strip()
        if "description" in payload and payload["description"] is not None:
            item.description = str(payload["description"]).strip()
        if "units" in payload:
            item.units = payload["units"]
        if "rate_per_unit_paise" in payload:
            item.rate_per_unit_paise = payload["rate_per_unit_paise"]
        if "effective_date" in payload:
            item.effective_date = payload["effective_date"]
        if old_status in ("APPROVED", "REJECTED"):
            item.status = "PENDING"
            item.approved_by = None
            item.approved_at = None

        await PayrollAuditService.log_event(
            session=session,
            entity_type="VariableInput",
            entity_id=item.id,
            action="UPDATE",
            company_id=item.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status=item.status,
            reason="Updated variable input",
        )
        await session.commit()
        await session.refresh(item)
        return item

    @classmethod
    async def delete_input(
        cls,
        session: AsyncSession,
        input_id: uuid.UUID,
        company_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> dict[str, str]:
        item = await cls.get_input(session, input_id, company_id)
        if getattr(item, "is_locked", False):
            raise HTTPException(status_code=409, detail="Locked variable inputs cannot be deleted.")
        await cls._assert_period_editable(session, item.period_id, company_id)
        await PayrollAuditService.log_event(
            session=session,
            entity_type="VariableInput",
            entity_id=item.id,
            action="DELETE",
            company_id=item.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=item.status,
            after_status="DELETED",
            reason="Deleted eligible variable input",
        )
        await session.delete(item)
        await session.commit()
        return {"id": str(input_id), "status": "DELETED"}

    @classmethod
    async def preview_bulk_inputs(
        cls, session: AsyncSession, file: UploadFile, company_id: Optional[uuid.UUID] = None
    ) -> dict[str, Any]:
        content = await file.read()
        text_stream = io.StringIO(content.decode("utf-8-sig", errors="ignore"))
        reader = csv.DictReader(text_stream)

        rows = []
        valid_rows = []
        row_num = 1
        for r in reader:
            emp_id_str = r.get("employeeId") or r.get("employee_id") or ""
            period_id_str = r.get("periodId") or r.get("period_id") or ""
            type_str = r.get("type") or "bonus"
            amount_str = r.get("amountPaise") or r.get("amount") or "0"
            desc = r.get("description") or "Variable input"

            errors = []
            parsed_emp = None
            if not emp_id_str.strip():
                errors.append("Missing employeeId")
            else:
                try:
                    parsed_emp = uuid.UUID(emp_id_str.strip())
                except ValueError:
                    errors.append("Invalid employeeId UUID")

            parsed_period = None
            if not period_id_str.strip():
                errors.append("Missing periodId")
            else:
                try:
                    parsed_period = uuid.UUID(period_id_str.strip())
                except ValueError:
                    errors.append("Invalid periodId UUID")

            parsed_amount = 0
            try:
                amount = as_decimal(amount_str)
                if amount != amount.to_integral_value():
                    raise ValueError("Amount must be an integer number of paise")
                parsed_amount = int(amount)
                if parsed_amount <= 0:
                    errors.append("Amount must be positive")
            except ValueError:
                errors.append("Invalid amount")

            is_valid = len(errors) == 0
            rows.append({
                "row_number": row_num,
                "is_valid": is_valid,
                "errors": errors,
            })
            if is_valid:
                valid_rows.append({
                    "employee_id": str(parsed_emp),
                    "period_id": str(parsed_period),
                    "type": type_str,
                    "amount_paise": parsed_amount,
                    "description": desc,
                })
            row_num += 1

        preview_token = f"var_tok_{uuid.uuid4().hex[:16]}"
        cache_data = {"company_id": str(company_id) if company_id else None, "rows": valid_rows}
        await redis_client.set(
            f"{cls.PREVIEW_PREFIX}{preview_token}", json.dumps(cache_data), ttl_seconds=1800
        )

        return {
            "previewToken": preview_token,
            "total_rows": len(rows),
            "valid_rows": len(valid_rows),
            "invalid_rows": len(rows) - len(valid_rows),
            "rows": rows,
        }

    @classmethod
    async def apply_bulk_inputs(
        cls, session: AsyncSession, preview_token: str, company_id: Optional[uuid.UUID] = None, user_id: Optional[uuid.UUID] = None, user_role: Optional[str] = None
    ) -> dict[str, Any]:
        cached = await redis_client.get(f"{cls.PREVIEW_PREFIX}{preview_token}")
        if not cached:
            raise HTTPException(status_code=400, detail="Preview token has expired or is invalid.")

        data = json.loads(cached)
        if company_id is None or data.get("company_id") != str(company_id):
            raise HTTPException(status_code=404, detail="Preview token not found.")
        valid_rows = data.get("rows", [])

        employee_ids = {uuid.UUID(item["employee_id"]) for item in valid_rows}
        if employee_ids:
            owned_ids = set((await session.execute(select(Employee.id).where(
                Employee.id.in_(employee_ids), Employee.company_id == company_id,
            ))).scalars().all())
            if owned_ids != employee_ids:
                raise HTTPException(status_code=404, detail="Employee not found.")
        period_ids = {uuid.UUID(item["period_id"]) for item in valid_rows if item.get("period_id")}
        if period_ids:
            known_periods = (await session.execute(select(PayrollPeriod.id, PayrollPeriod.company_id).where(
                PayrollPeriod.id.in_(period_ids),
            ))).all()
            if any(owner != company_id for _, owner in known_periods):
                raise HTTPException(status_code=404, detail="Payroll period not found.")

        for pid in period_ids:
            await cls._assert_period_editable(session, pid, company_id)

        applied = 0
        for item in valid_rows:
            var_item = VariableInput(
                id=uuid.uuid4(),
                employee_id=uuid.UUID(item["employee_id"]),
                period_id=uuid.UUID(item["period_id"]),
                company_id=company_id,
                type=item["type"],
                amount_paise=item["amount_paise"],
                description=item["description"],
                status="PENDING",
            )
            session.add(var_item)
            applied += 1

        await session.commit()
        await redis_client.delete(f"{cls.PREVIEW_PREFIX}{preview_token}")

        return {"message": f"Successfully applied {applied} variable inputs.", "applied_count": applied}
