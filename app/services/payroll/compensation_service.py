"""Service for Employee Compensation, Salary Revisions, and Bulk Imports."""

from __future__ import annotations

import csv
import io
import json
import logging
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, List, Optional

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.core.redis_client import redis_client
from app.models.employee import Employee
from app.models.payroll_models import Compensation, CompensationRevision
from app.services.payroll.audit_service import PayrollAuditService
from app.services.payroll.money import as_decimal

logger = logging.getLogger(__name__)


class CompensationService:
    """Business logic for employee compensation packages and revisions."""

    PREVIEW_PREFIX = "payroll:comp_preview:"

    @staticmethod
    async def _require_employee(session: AsyncSession, employee_id: uuid.UUID, company_id: uuid.UUID) -> Employee:
        employee = (await session.execute(select(Employee).where(
            Employee.id == employee_id, Employee.company_id == company_id,
        ))).scalar_one_or_none()
        if employee is None:
            raise HTTPException(status_code=404, detail="Employee not found.")
        return employee

    @classmethod
    async def list_compensations(
        cls,
        session: AsyncSession,
        company_id: Optional[uuid.UUID] = None,
        page: int = 1,
        limit: int = 20,
        department: Optional[str] = None,
        search: Optional[str] = None,
    ) -> dict[str, Any]:
        stmt = (
            select(Compensation)
            .join(Employee, Compensation.employee_id == Employee.id)
            .where(Compensation.status == "ACTIVE")
        )
        if company_id:
            stmt = stmt.where(Compensation.company_id == company_id, Employee.company_id == company_id)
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
        stmt = stmt.order_by(desc(Compensation.created_at)).offset(offset).limit(limit)
        items = (await session.execute(stmt)).scalars().all()

        return {
            "items": items,
            "total": total,
            "page": page,
            "limit": limit,
        }

    @classmethod
    async def get_employee_compensation(
        cls, session: AsyncSession, employee_id: uuid.UUID, company_id: uuid.UUID
    ) -> Compensation:
        await cls._require_employee(session, employee_id, company_id)
        stmt = select(Compensation).where(
            Compensation.employee_id == employee_id,
            Compensation.company_id == company_id,
            Compensation.status == "ACTIVE",
        )
        comp = (await session.execute(stmt)).scalar_one_or_none()
        if not comp:
            raise HTTPException(status_code=404, detail="Active compensation not found.")
        return comp

    @classmethod
    async def assign_or_update_compensation(
        cls,
        session: AsyncSession,
        employee_id: uuid.UUID,
        ctc_annual_paise: int,
        company_id: uuid.UUID,
        basic_monthly_paise: Optional[int] = None,
        hra_monthly_paise: Optional[int] = None,
        special_allowance_monthly_paise: Optional[int] = None,
        effective_date: Optional[date] = None,
        remarks: Optional[str] = None,
        currency: Optional[str] = None,
        fx_rate_to_inr: Optional[Decimal | str | float] = None,
    ) -> Compensation:
        from app.services.payroll.global_payroll import normalize_currency, positive_fx_rate
        emp = await cls._require_employee(session, employee_id, company_id)
        stmt = select(Compensation).where(
            Compensation.employee_id == employee_id,
            Compensation.company_id == company_id,
            Compensation.status == "ACTIVE",
        )
        comp = (await session.execute(stmt)).scalar_one_or_none()
        try:
            previous_currency = getattr(comp, "currency", "INR") if comp else "INR"
            target_currency = normalize_currency(currency or previous_currency)
            if fx_rate_to_inr is not None:
                target_fx = positive_fx_rate(fx_rate_to_inr)
            elif comp is not None and target_currency == previous_currency:
                target_fx = positive_fx_rate(getattr(comp, "fx_rate_to_inr", 1))
            elif target_currency == "INR":
                target_fx = Decimal("1")
            else:
                raise ValueError("An explicit FX rate to INR is required when assigning non-INR compensation.")
            if target_currency == "INR" and target_fx != Decimal("1"):
                raise ValueError("INR compensation must use an FX rate of 1.")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if isinstance(ctc_annual_paise, bool) or not isinstance(ctc_annual_paise, int) or ctc_annual_paise < 0:
            raise HTTPException(status_code=422, detail="Annual CTC must be a non-negative integer number of paise.")
        monthly_ctc = ctc_annual_paise // 12
        basic = basic_monthly_paise if basic_monthly_paise is not None else monthly_ctc // 2
        hra = hra_monthly_paise if hra_monthly_paise is not None else basic * 40 // 100
        special = special_allowance_monthly_paise if special_allowance_monthly_paise is not None else max(0, monthly_ctc - (basic + hra))
        if min(basic, hra, special) < 0 or basic + hra + special > monthly_ctc:
            raise HTTPException(status_code=422, detail="Compensation components exceed the monthly CTC allocation.")
        eff_date = effective_date or date.today()

        if not comp:
            comp = Compensation(
                id=uuid.uuid4(),
                employee_id=employee_id,
                company_id=emp.company_id,
                ctc_annual_paise=ctc_annual_paise,
                basic_monthly_paise=basic,
                hra_monthly_paise=hra,
                special_allowance_monthly_paise=special,
                currency=target_currency,
                fx_rate_to_inr=target_fx,
                effective_date=eff_date,
                status="ACTIVE",
                remarks=remarks,
            )
            session.add(comp)
        else:
            comp.ctc_annual_paise = ctc_annual_paise
            comp.basic_monthly_paise = basic
            comp.hra_monthly_paise = hra
            comp.special_allowance_monthly_paise = special
            comp.currency = target_currency
            comp.fx_rate_to_inr = target_fx
            comp.effective_date = eff_date
            comp.remarks = remarks

        await session.commit()
        await session.refresh(comp)
        return comp

    @classmethod
    async def create_compensation_revision(
        cls,
        session: AsyncSession,
        employee_id: uuid.UUID,
        new_ctc_annual_paise: int,
        effective_date: date,
        reason: str,
        company_id: uuid.UUID,
        notes: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
    ) -> CompensationRevision:
        await cls._require_employee(session, employee_id, company_id)
        curr_comp = (await session.execute(select(Compensation).where(
            Compensation.employee_id == employee_id, Compensation.company_id == company_id,
            Compensation.status == "ACTIVE",
        ))).scalar_one_or_none()
        current_ctc = curr_comp.ctc_annual_paise if curr_comp else 0

        revision = CompensationRevision(
            id=uuid.uuid4(),
            employee_id=employee_id,
            company_id=company_id,
            current_ctc_annual_paise=current_ctc,
            new_ctc_annual_paise=new_ctc_annual_paise,
            effective_date=effective_date,
            reason=reason,
            notes=notes,
            status="PENDING",
        )
        session.add(revision)
        await session.commit()
        await session.refresh(revision)

        await PayrollAuditService.log_event(
            session=session,
            entity_type="CompensationRevision",
            entity_id=revision.id,
            action="CREATE",
            company_id=revision.company_id,
            actor_id=user_id,
            before_status=None,
            after_status="PENDING",
            reason=reason,
        )
        return revision

    @classmethod
    async def approve_compensation_revision(
        cls,
        session: AsyncSession,
        revision_id: uuid.UUID,
        company_id: uuid.UUID,
        remarks: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> CompensationRevision:
        stmt = select(CompensationRevision).where(CompensationRevision.id == revision_id, CompensationRevision.company_id == company_id)
        revision = (await session.execute(stmt)).scalar_one_or_none()
        if not revision:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Compensation revision '{revision_id}' not found.",
            )
        await cls._require_employee(session, revision.employee_id, company_id)
        if revision.status != "PENDING":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Revision cannot be approved in '{revision.status}' state.",
            )

        old_status = revision.status
        revision.status = "APPROVED"
        revision.approved_by = user_id
        revision.approved_at = datetime.now()
        revision.remarks = remarks

        # Supersede existing active compensation
        curr_stmt = select(Compensation).where(
            Compensation.employee_id == revision.employee_id,
            Compensation.company_id == company_id,
            Compensation.status == "ACTIVE",
        )
        curr = (await session.execute(curr_stmt)).scalar_one_or_none()
        if curr:
            curr.status = "SUPERSEDED"

        # Apply new active compensation
        basic_paise = (revision.new_ctc_annual_paise // 12) // 2
        hra_paise = basic_paise * 40 // 100
        special_paise = max(0, (revision.new_ctc_annual_paise // 12) - (basic_paise + hra_paise))

        new_comp = Compensation(
            id=uuid.uuid4(),
            employee_id=revision.employee_id,
            company_id=revision.company_id,
            ctc_annual_paise=revision.new_ctc_annual_paise,
            basic_monthly_paise=basic_paise,
            hra_monthly_paise=hra_paise,
            special_allowance_monthly_paise=special_paise,
            effective_date=revision.effective_date,
            status="ACTIVE",
            remarks=remarks or f"Revision applied from request {revision.id}",
        )
        session.add(new_comp)

        await PayrollAuditService.log_event(
            session=session,
            entity_type="CompensationRevision",
            entity_id=revision.id,
            action="APPROVE",
            company_id=revision.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="APPROVED",
            reason=remarks or "Approved revision",
        )
        await session.commit()
        await session.refresh(revision)
        return revision

    @classmethod
    async def reject_compensation_revision(
        cls,
        session: AsyncSession,
        revision_id: uuid.UUID,
        company_id: uuid.UUID,
        reason: str,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> CompensationRevision:
        stmt = select(CompensationRevision).where(CompensationRevision.id == revision_id, CompensationRevision.company_id == company_id)
        revision = (await session.execute(stmt)).scalar_one_or_none()
        if not revision:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Compensation revision '{revision_id}' not found.",
            )
        await cls._require_employee(session, revision.employee_id, company_id)
        if revision.status != "PENDING":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Revision cannot be rejected in '{revision.status}' state.",
            )

        old_status = revision.status
        revision.status = "REJECTED"
        revision.rejected_by = user_id
        revision.rejected_at = datetime.now()
        revision.rejection_reason = reason

        await PayrollAuditService.log_event(
            session=session,
            entity_type="CompensationRevision",
            entity_id=revision.id,
            action="REJECT",
            company_id=revision.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="REJECTED",
            reason=reason,
        )
        await session.commit()
        await session.refresh(revision)
        return revision

    @classmethod
    async def preview_bulk_import(
        cls, session: AsyncSession, file: UploadFile, company_id: Optional[uuid.UUID] = None
    ) -> dict[str, Any]:
        content = await file.read()
        text_stream = io.StringIO(content.decode("utf-8-sig", errors="ignore"))
        reader = csv.DictReader(text_stream)

        rows = []
        valid_rows = []
        row_num = 1
        for r in reader:
            emp_id_str = r.get("employeeId") or r.get("employee_id") or r.get("Employee ID") or ""
            ctc_str = r.get("ctcAnnualPaise") or r.get("ctc_annual_paise") or r.get("annual_ctc") or r.get("CTC") or ""

            errors = []
            parsed_emp_id = None
            if not emp_id_str.strip():
                errors.append("Missing employeeId")
            else:
                try:
                    parsed_emp_id = uuid.UUID(emp_id_str.strip())
                    emp_exists = (
                        await session.execute(
                            select(Employee)
                            .options(load_only(Employee.id, Employee.company_id))
                            .where(Employee.id == parsed_emp_id, Employee.company_id == company_id)
                        )
                    ).scalar_one_or_none()
                    if not emp_exists:
                        errors.append(f"Employee '{emp_id_str}' does not exist")
                except ValueError:
                    errors.append(f"Invalid UUID for employeeId: '{emp_id_str}'")

            parsed_ctc = 0
            if not ctc_str.strip():
                errors.append("Missing CTC")
            else:
                try:
                    amount = as_decimal(ctc_str.strip())
                    if amount != amount.to_integral_value():
                        raise ValueError("CTC must be an integer number of paise")
                    parsed_ctc = int(amount)
                    if parsed_ctc <= 0:
                        errors.append("CTC must be greater than zero")
                except ValueError:
                    errors.append(f"Invalid integer CTC: '{ctc_str}'")

            is_valid = len(errors) == 0
            row_data = {
                "row_number": row_num,
                "employee_id": str(parsed_emp_id) if parsed_emp_id else emp_id_str,
                "ctc_annual_paise": parsed_ctc,
                "is_valid": is_valid,
                "errors": errors,
            }
            rows.append(row_data)
            if is_valid:
                valid_rows.append({
                    "employee_id": str(parsed_emp_id),
                    "ctc_annual_paise": parsed_ctc,
                })
            row_num += 1

        preview_token = f"tok_{uuid.uuid4().hex[:16]}"
        cache_data = {
            "company_id": str(company_id) if company_id else None,
            "valid_rows": valid_rows,
        }
        await redis_client.set(
            f"{cls.PREVIEW_PREFIX}{preview_token}",
            json.dumps(cache_data),
            ttl_seconds=1800,  # 30 mins TTL
        )

        return {
            "previewToken": preview_token,
            "total_rows": len(rows),
            "valid_rows": len(valid_rows),
            "invalid_rows": len(rows) - len(valid_rows),
            "rows": rows,
        }

    @classmethod
    async def apply_bulk_import(
        cls,
        session: AsyncSession,
        preview_token: str,
        company_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> dict[str, Any]:
        cached = await redis_client.get(f"{cls.PREVIEW_PREFIX}{preview_token}")
        if not cached:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Preview token has expired or is invalid. Please upload the file again to preview.",
            )

        data = json.loads(cached)
        if company_id is None or data.get("company_id") != str(company_id):
            raise HTTPException(status_code=404, detail="Preview token not found.")
        valid_rows = data.get("valid_rows", [])

        # Validate every row before changing any existing compensation.
        for item in valid_rows:
            await cls._require_employee(session, uuid.UUID(item["employee_id"]), company_id)

        applied_count = 0
        for item in valid_rows:
            emp_id = uuid.UUID(item["employee_id"])
            ctc_paise = int(item["ctc_annual_paise"])

            # Supersede current
            curr_stmt = select(Compensation).where(
                Compensation.employee_id == emp_id, Compensation.company_id == company_id, Compensation.status == "ACTIVE"
            )
            curr = (await session.execute(curr_stmt)).scalar_one_or_none()
            if curr:
                curr.status = "SUPERSEDED"

            basic_paise = (ctc_paise // 12) // 2
            hra_paise = basic_paise * 40 // 100
            special_paise = max(0, (ctc_paise // 12) - (basic_paise + hra_paise))

            new_comp = Compensation(
                id=uuid.uuid4(),
                employee_id=emp_id,
                company_id=company_id,
                ctc_annual_paise=ctc_paise,
                basic_monthly_paise=basic_paise,
                hra_monthly_paise=hra_paise,
                special_allowance_monthly_paise=special_paise,
                effective_date=date.today(),
                status="ACTIVE",
                remarks="Applied via bulk import",
            )
            session.add(new_comp)
            applied_count += 1

        await session.commit()
        # Invalidate token
        await redis_client.delete(f"{cls.PREVIEW_PREFIX}{preview_token}")

        return {
            "message": f"Successfully applied compensation for {applied_count} employees.",
            "applied_count": applied_count,
        }
