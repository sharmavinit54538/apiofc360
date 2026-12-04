"""Service for Employee Compensation, Salary Revisions, and Bulk Imports."""

from __future__ import annotations

import csv
import io
import json
import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, List, Optional

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import asc, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.core.redis_client import redis_client
from app.models.employee import Employee
from app.models.payroll import PayrollAuditLog, PayrollRun, Payslip
from app.models.payroll_models import ArrearLedger, Compensation, CompensationRevision, PayrollPeriod
from app.services.payroll.arrear_service import ArrearService
from app.services.payroll.audit_service import PayrollAuditService
from app.services.payroll.money import as_decimal, round_paise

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
    def resolve_period_compensation_segments(
        cls,
        versions: list[Compensation],
        period_start: date,
        period_end: date,
    ) -> list[tuple[Compensation, date, date, int]]:
        """Resolve non-overlapping effective-dated compensation segments intersecting [period_start, period_end]."""
        usable = [
            c
            for c in versions
            if str(getattr(c, "status", "") or "").upper() in {"ACTIVE", "SCHEDULED", "SUPERSEDED"}
        ]
        if not usable:
            return []

        usable.sort(
            key=lambda c: (
                c.effective_date,
                int(getattr(c, "version_number", 1) or 1),
                str(c.id),
            )
        )

        # Collapse exact duplicate effective_date rows by keeping highest version_number
        deduped: list[Compensation] = []
        for row in usable:
            if deduped and deduped[-1].effective_date == row.effective_date:
                deduped[-1] = row
            else:
                deduped.append(row)

        segments: list[tuple[Compensation, date, date, int]] = []
        for idx, comp in enumerate(deduped):
            start_d = comp.effective_date
            explicit_end = getattr(comp, "effective_to", None)
            if idx + 1 < len(deduped):
                next_end = deduped[idx + 1].effective_date - timedelta(days=1)
                eff_end = min(explicit_end, next_end) if explicit_end else next_end
            else:
                eff_end = explicit_end or date.max

            if eff_end < start_d:
                continue
            seg_start = max(period_start, start_d)
            seg_end = min(period_end, eff_end)
            if seg_start <= seg_end:
                seg_days = (seg_end - seg_start).days + 1
                segments.append((comp, seg_start, seg_end, seg_days))
        return segments

    @classmethod
    async def get_employee_compensation(
        cls,
        session: AsyncSession,
        employee_id: uuid.UUID,
        company_id: uuid.UUID,
        *,
        as_of: Optional[date] = None,
    ) -> Compensation:
        await cls._require_employee(session, employee_id, company_id)
        ref_date = as_of or date.today()
        stmt = (
            select(Compensation)
            .where(
                Compensation.employee_id == employee_id,
                Compensation.company_id == company_id,
                Compensation.status.in_(("ACTIVE", "SCHEDULED", "SUPERSEDED")),
            )
            .order_by(asc(Compensation.effective_date), asc(Compensation.created_at))
        )
        versions = list((await session.execute(stmt)).scalars().all())
        segments = cls.resolve_period_compensation_segments(versions, ref_date, ref_date)
        if segments:
            return segments[-1][0]

        active_stmt = select(Compensation).where(
            Compensation.employee_id == employee_id,
            Compensation.company_id == company_id,
            Compensation.status == "ACTIVE",
            Compensation.effective_date <= ref_date,
        )
        comp = (await session.execute(active_stmt)).scalars().first()
        if not comp:
            raise HTTPException(status_code=404, detail="Active compensation not found.")
        return comp

    @classmethod
    async def get_compensation_history(
        cls, session: AsyncSession, employee_id: uuid.UUID, company_id: uuid.UUID
    ) -> list[Compensation]:
        await cls._require_employee(session, employee_id, company_id)
        stmt = (
            select(Compensation)
            .where(
                Compensation.employee_id == employee_id,
                Compensation.company_id == company_id,
            )
            .order_by(desc(Compensation.effective_date), desc(Compensation.version_number), desc(Compensation.created_at))
        )
        return list((await session.execute(stmt)).scalars().all())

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
        versions = list(
            (
                await session.execute(
                    select(Compensation)
                    .where(
                        Compensation.employee_id == employee_id,
                        Compensation.company_id == company_id,
                        Compensation.status.in_(("ACTIVE", "SCHEDULED", "SUPERSEDED")),
                    )
                    .order_by(asc(Compensation.effective_date), asc(Compensation.created_at))
                )
            ).scalars().all()
        )
        curr_active = next((c for c in reversed(versions) if c.status == "ACTIVE"), None)
        try:
            previous_currency = getattr(curr_active, "currency", "INR") if curr_active else "INR"
            target_currency = normalize_currency(currency or previous_currency)
            if fx_rate_to_inr is not None:
                target_fx = positive_fx_rate(fx_rate_to_inr)
            elif curr_active is not None and target_currency == previous_currency:
                target_fx = positive_fx_rate(getattr(curr_active, "fx_rate_to_inr", 1))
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
        today = date.today()

        next_ver = max((int(getattr(v, "version_number", 1) or 1) for v in versions), default=0) + 1
        target_status = "SCHEDULED" if eff_date > today else "ACTIVE"

        for existing in versions:
            if existing.effective_date == eff_date and existing.status in {"ACTIVE", "SCHEDULED"}:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Overlapping compensation version already exists effective {eff_date}.",
                )
            if existing.effective_date < eff_date and (existing.effective_to is None or existing.effective_to >= eff_date):
                existing.effective_to = eff_date - timedelta(days=1)
                if target_status == "ACTIVE" and existing.status == "ACTIVE":
                    existing.status = "SUPERSEDED"

        later_versions = [v for v in versions if v.effective_date > eff_date and v.status in {"ACTIVE", "SCHEDULED"}]
        eff_to = min(v.effective_date for v in later_versions) - timedelta(days=1) if later_versions else None
        if later_versions and target_status == "ACTIVE" and later_versions[0].effective_date <= today:
            target_status = "SUPERSEDED"

        new_comp = Compensation(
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
            effective_to=eff_to,
            version_number=next_ver,
            status=target_status,
            remarks=remarks,
        )
        session.add(new_comp)
        await session.commit()
        await session.refresh(new_comp)
        return new_comp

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
        existing_pending = (
            await session.execute(
                select(CompensationRevision).where(
                    CompensationRevision.employee_id == employee_id,
                    CompensationRevision.company_id == company_id,
                    CompensationRevision.effective_date == effective_date,
                    CompensationRevision.status == "PENDING",
                )
            )
        ).scalar_one_or_none()
        if existing_pending is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A pending compensation revision already exists for effective date {effective_date}.",
            )

        versions = list(
            (
                await session.execute(
                    select(Compensation).where(
                        Compensation.employee_id == employee_id,
                        Compensation.company_id == company_id,
                        Compensation.status.in_(("ACTIVE", "SCHEDULED")),
                    )
                )
            ).scalars().all()
        )
        segments = cls.resolve_period_compensation_segments(versions, effective_date, effective_date)
        curr_comp = segments[-1][0] if segments else next((c for c in versions if c.status == "ACTIVE"), None)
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
            created_by=user_id,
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
        stmt = select(CompensationRevision).where(
            CompensationRevision.id == revision_id,
            CompensationRevision.company_id == company_id,
        )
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

        # Enforce maker-checker (P-10)
        from app.api.payroll.permissions import enforce_maker_checker

        maker_ids: list[uuid.UUID] = []
        if getattr(revision, "created_by", None):
            maker_ids.append(revision.created_by)
        else:
            create_log = (
                await session.execute(
                    select(PayrollAuditLog)
                    .where(
                        PayrollAuditLog.entity_type == "CompensationRevision",
                        PayrollAuditLog.entity_id == revision.id,
                        PayrollAuditLog.action == "CREATE",
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if create_log and create_log.actor_id:
                maker_ids.append(create_log.actor_id)

        await enforce_maker_checker(
            session,
            entity_type="CompensationRevision",
            entity_id=revision.id,
            company_id=company_id,
            maker_ids=maker_ids,
            approver_id=user_id,
            actor_role=user_role,
            action="APPROVE",
            before_status=revision.status,
            reason=remarks or "Approve salary revision",
        )

        # Load all compensation versions to prevent overlapping periods & preserve history
        versions = list(
            (
                await session.execute(
                    select(Compensation)
                    .where(
                        Compensation.employee_id == revision.employee_id,
                        Compensation.company_id == company_id,
                        Compensation.status.in_(("ACTIVE", "SCHEDULED", "SUPERSEDED")),
                    )
                    .order_by(asc(Compensation.effective_date), asc(Compensation.created_at))
                )
            ).scalars().all()
        )
        if any(
            v.effective_date == revision.effective_date and v.status in {"ACTIVE", "SCHEDULED"}
            for v in versions
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"An active or scheduled compensation already starts on {revision.effective_date}.",
            )

        old_status = revision.status
        today = date.today()
        is_future_effective = revision.effective_date > today

        revision.status = "APPROVED"
        revision.approved_by = user_id
        revision.approved_at = datetime.now(timezone.utc)
        revision.remarks = remarks

        next_ver = max((int(getattr(v, "version_number", 1) or 1) for v in versions), default=0) + 1

        # Close open range of prior version(s) without overwriting currently active pay if future-effective
        prior_candidates = [v for v in versions if v.effective_date < revision.effective_date]
        for prev in prior_candidates:
            if prev.effective_to is None or prev.effective_to >= revision.effective_date:
                prev.effective_to = revision.effective_date - timedelta(days=1)
            if not is_future_effective and prev.status == "ACTIVE":
                prev.status = "SUPERSEDED"

        later_candidates = [v for v in versions if v.effective_date > revision.effective_date and v.status in {"ACTIVE", "SCHEDULED"}]
        eff_to = min(v.effective_date for v in later_candidates) - timedelta(days=1) if later_candidates else None

        new_monthly_ctc = revision.new_ctc_annual_paise // 12
        basic_paise = new_monthly_ctc // 2
        hra_paise = basic_paise * 40 // 100
        special_paise = max(0, new_monthly_ctc - (basic_paise + hra_paise))

        new_comp_status = "SCHEDULED" if is_future_effective else "ACTIVE"
        new_comp = Compensation(
            id=uuid.uuid4(),
            employee_id=revision.employee_id,
            company_id=revision.company_id,
            ctc_annual_paise=revision.new_ctc_annual_paise,
            basic_monthly_paise=basic_paise,
            hra_monthly_paise=hra_paise,
            special_allowance_monthly_paise=special_paise,
            effective_date=revision.effective_date,
            effective_to=eff_to,
            version_number=next_ver,
            revision_id=revision.id,
            status=new_comp_status,
            remarks=remarks or f"Revision applied from request {revision.id}",
        )
        session.add(new_comp)

        # P-08 Retrospective revisions: compute arrear delta on ALREADY FINALIZED/PAID runs
        # without ever mutating finalized historical payslips!
        retro_arrear_paise = 0
        if revision.effective_date < today:
            finalized_runs = (
                await session.execute(
                    select(PayrollRun, Payslip)
                    .join(Payslip, Payslip.payroll_run_id == PayrollRun.id)
                    .where(
                        PayrollRun.company_id == company_id,
                        Payslip.employee_id == revision.employee_id,
                        PayrollRun.status.in_(("APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID")),
                    )
                )
            ).all()
            import calendar
            total_delta_paise = 0
            covered_run_ids: list[str] = []
            for f_run, _ps in finalized_runs:
                last_day = calendar.monthrange(f_run.period_year, f_run.period_month)[1]
                p_start = date(f_run.period_year, f_run.period_month, 1)
                p_end = date(f_run.period_year, f_run.period_month, last_day)
                if p_end < revision.effective_date:
                    continue
                ov_start = max(p_start, revision.effective_date)
                ov_end = min(p_end, eff_to or date.max)
                if ov_start <= ov_end:
                    overlap_days = (ov_end - ov_start).days + 1
                    period_days = (p_end - p_start).days + 1
                    old_monthly_paise = revision.current_ctc_annual_paise // 12
                    monthly_diff = new_monthly_ctc - old_monthly_paise
                    if monthly_diff != 0:
                        seg_delta = round_paise(Decimal(monthly_diff) * Decimal(overlap_days) / Decimal(period_days))
                        total_delta_paise += seg_delta
                        covered_run_ids.append(str(f_run.id))
            if total_delta_paise != 0:
                retro_arrear_paise = total_delta_paise
                await ArrearService.create_arrear(
                    session,
                    employee_id=revision.employee_id,
                    company_id=company_id,
                    arrear_type="SALARY_REVISION",
                    amount_paise=total_delta_paise,
                    calculation_json={
                        "revision_id": str(revision.id),
                        "effective_date": revision.effective_date.isoformat(),
                        "old_ctc_annual_paise": revision.current_ctc_annual_paise,
                        "new_ctc_annual_paise": revision.new_ctc_annual_paise,
                        "covered_run_ids": covered_run_ids,
                    },
                    created_by=user_id,
                )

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
            extra_data={
                "effective_date": revision.effective_date.isoformat(),
                "compensation_status": new_comp_status,
                "retro_arrear_paise": retro_arrear_paise,
            },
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
        today = date.today()
        for item in valid_rows:
            emp_id = uuid.UUID(item["employee_id"])
            ctc_paise = int(item["ctc_annual_paise"])

            versions = list(
                (
                    await session.execute(
                        select(Compensation)
                        .where(Compensation.employee_id == emp_id, Compensation.company_id == company_id)
                        .order_by(asc(Compensation.effective_date), asc(Compensation.created_at))
                    )
                ).scalars().all()
            )
            next_ver = max((int(getattr(v, "version_number", 1) or 1) for v in versions), default=0) + 1
            for curr in versions:
                if curr.status == "ACTIVE" and curr.effective_date <= today:
                    curr.status = "SUPERSEDED"
                    if curr.effective_to is None or curr.effective_to >= today:
                        curr.effective_to = today - timedelta(days=1)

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
                effective_date=today,
                version_number=next_ver,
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
