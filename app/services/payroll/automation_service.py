"""Payroll automation workflows service (strictly manual Approval & Finalize)."""

from __future__ import annotations

import logging
import uuid
from calendar import monthrange
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import desc, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.company import Company
from app.models.employee import Employee
from app.models.employee_bank_account import EmployeeBankAccount
from app.models.leave import LeaveRequest
from app.models.payroll import PayrollAuditLog, PayrollRun, SalaryStructure, StatutoryComplianceConfig
from app.models.payroll_models import Compensation, PayrollPeriod, VariableInput

logger = logging.getLogger(__name__)

AUTOMATION_ENTITY_TYPE = "PayrollAutomation"

DEFAULT_AUTOMATION_SETTINGS: dict[str, Any] = {
    "auto_create_cycle": False,
    "cycle_start_day": 1,
    "cutoff_day": 25,
    "pay_day": 28,
    "auto_lock_attendance": False,
    "auto_sync_overtime": True,
    "auto_apply_recurring_deductions": True,
    "auto_assign_default_structure": True,
    "default_salary_structure_id": None,
    "readiness_reminders_enabled": True,
    "reminder_days_before_cutoff": 3,
    "auto_run_draft": False,
    "auto_run_day": 26,
    "auto_post_finalize_payslips": True,
    "auto_post_finalize_statutory_pack": True,
    "auto_post_finalize_bank_file": True,
    "auto_send_payslip_emails": False,
}

_DAY_FIELDS = ("cycle_start_day", "cutoff_day", "pay_day", "auto_run_day")
_BOOL_FIELDS = (
    "auto_create_cycle",
    "auto_lock_attendance",
    "auto_sync_overtime",
    "auto_apply_recurring_deductions",
    "auto_assign_default_structure",
    "readiness_reminders_enabled",
    "auto_run_draft",
    "auto_post_finalize_payslips",
    "auto_post_finalize_statutory_pack",
    "auto_post_finalize_bank_file",
    "auto_send_payslip_emails",
)


def compute_ctc_split(annual_ctc: Decimal) -> dict[str, Decimal]:
    """Derive standard monthly Basic (50%), HRA (40% of Basic), and Special Allowance from annual CTC."""
    if annual_ctc <= 0:
        zero = Decimal("0.00")
        return {
            "annual_ctc": zero,
            "basic_monthly": zero,
            "hra_monthly": zero,
            "special_allowance_monthly": zero,
        }
    monthly = annual_ctc / Decimal("12")
    basic = (monthly * Decimal("0.50")).quantize(Decimal("0.01"))
    hra = (basic * Decimal("0.40")).quantize(Decimal("0.01"))
    special = max(Decimal("0.00"), (monthly - basic - hra).quantize(Decimal("0.01")))
    return {
        "annual_ctc": annual_ctc.quantize(Decimal("0.01")),
        "basic_monthly": basic,
        "hra_monthly": hra,
        "special_allowance_monthly": special,
    }


class PayrollAutomationService:
    """Tenant-scoped payroll automation workflows. Approval & Finalize always remain manual."""

    @classmethod
    async def get_settings(cls, session: AsyncSession, company_id: uuid.UUID) -> dict[str, Any]:
        company = (
            await session.execute(select(Company).where(Company.id == company_id))
        ).scalar_one_or_none()
        if company is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
        hr_cfg = company.hr_settings if isinstance(company.hr_settings, dict) else {}
        saved = hr_cfg.get("payroll_automation") if isinstance(hr_cfg.get("payroll_automation"), dict) else {}
        return {**DEFAULT_AUTOMATION_SETTINGS, **saved}

    @classmethod
    async def update_settings(
        cls,
        session: AsyncSession,
        company_id: uuid.UUID,
        payload: dict[str, Any],
        *,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
    ) -> dict[str, Any]:
        company = (
            await session.execute(select(Company).where(Company.id == company_id))
        ).scalar_one_or_none()
        if company is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")

        hr_cfg = dict(company.hr_settings) if isinstance(company.hr_settings, dict) else {}
        current = dict(hr_cfg.get("payroll_automation")) if isinstance(hr_cfg.get("payroll_automation"), dict) else {}
        merged = {**DEFAULT_AUTOMATION_SETTINGS, **current}

        for key in _BOOL_FIELDS:
            if key in payload and payload[key] is not None:
                merged[key] = bool(payload[key])

        for key in _DAY_FIELDS:
            if key in payload and payload[key] is not None:
                try:
                    val = int(payload[key])
                except (TypeError, ValueError):
                    raise HTTPException(status_code=422, detail=f"{key} must be an integer between 1 and 28.")
                if not 1 <= val <= 28:
                    raise HTTPException(status_code=422, detail=f"{key} must be between 1 and 28.")
                merged[key] = val

        if "reminder_days_before_cutoff" in payload and payload["reminder_days_before_cutoff"] is not None:
            try:
                val = int(payload["reminder_days_before_cutoff"])
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail="reminder_days_before_cutoff must be an integer.")
            if not 1 <= val <= 14:
                raise HTTPException(status_code=422, detail="reminder_days_before_cutoff must be between 1 and 14.")
            merged["reminder_days_before_cutoff"] = val

        if "default_salary_structure_id" in payload:
            raw_sid = payload["default_salary_structure_id"]
            if raw_sid in (None, ""):
                merged["default_salary_structure_id"] = None
            else:
                try:
                    merged["default_salary_structure_id"] = str(uuid.UUID(str(raw_sid)))
                except (TypeError, ValueError):
                    raise HTTPException(status_code=422, detail="Invalid default_salary_structure_id.")

        hr_cfg["payroll_automation"] = merged
        company.hr_settings = hr_cfg

        await cls.log_job(
            session,
            company_id=company_id,
            job_name="settings_update",
            job_status="SUCCESS",
            records_processed=1,
            details={"updated_keys": sorted(k for k in payload.keys() if k in DEFAULT_AUTOMATION_SETTINGS)},
            actor_id=actor_id,
            actor_role=actor_role,
            commit=False,
        )
        await session.commit()
        return merged

    @classmethod
    async def log_job(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        job_name: str,
        job_status: str,
        records_processed: int = 0,
        period_id: Optional[uuid.UUID] = None,
        error_message: Optional[str] = None,
        details: Optional[dict[str, Any]] = None,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = "system",
        commit: bool = True,
    ) -> PayrollAuditLog:
        entry = PayrollAuditLog(
            id=uuid.uuid4(),
            company_id=company_id,
            entity_type=AUTOMATION_ENTITY_TYPE,
            entity_id=period_id,
            action=job_name.upper()[:50],
            actor_id=actor_id,
            actor_role=(actor_role or "system")[:30],
            old_status=None,
            new_status=job_status.upper()[:30],
            reason=(error_message or f"{job_name}: {records_processed} record(s) processed")[:500],
            result=job_status.upper()[:32],
            extra_data={"records_processed": records_processed, **(details or {})},
        )
        session.add(entry)
        if commit:
            await session.commit()
        return entry

    @classmethod
    async def list_logs(
        cls,
        session: AsyncSession,
        company_id: uuid.UUID,
        *,
        page: int = 1,
        limit: int = 20,
        job_name: Optional[str] = None,
        status_filter: Optional[str] = None,
    ) -> dict[str, Any]:
        stmt = select(PayrollAuditLog).where(
            PayrollAuditLog.company_id == company_id,
            PayrollAuditLog.entity_type == AUTOMATION_ENTITY_TYPE,
        )
        if job_name:
            stmt = stmt.where(func.upper(PayrollAuditLog.action) == job_name.strip().upper())
        if status_filter:
            stmt = stmt.where(func.upper(PayrollAuditLog.new_status) == status_filter.strip().upper())

        total = int((await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0)
        offset = max(0, (page - 1) * limit)
        rows = (
            await session.execute(
                stmt.order_by(desc(PayrollAuditLog.created_at)).offset(offset).limit(limit)
            )
        ).scalars().all()

        items = [
            {
                "id": str(r.id),
                "job_name": r.action,
                "cycle_id": str(r.entity_id) if r.entity_id else None,
                "status": r.new_status or r.result,
                "records_processed": int((r.extra_data or {}).get("records_processed", 0)) if isinstance(r.extra_data, dict) else 0,
                "error_message": r.reason if (r.new_status or "").upper() in {"FAILED", "ERROR"} else None,
                "message": r.reason,
                "details": r.extra_data if isinstance(r.extra_data, dict) else {},
                "timestamp": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]
        return {"items": items, "total": total, "page": page, "limit": limit}

    @classmethod
    async def auto_create_monthly_cycle(
        cls,
        session: AsyncSession,
        company_id: uuid.UUID,
        *,
        target_year: Optional[int] = None,
        target_month: Optional[int] = None,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: str = "system",
    ) -> dict[str, Any]:
        today = date.today()
        yr = target_year or today.year
        mo = target_month or today.month
        existing = (
            await session.execute(
                select(PayrollPeriod).where(
                    PayrollPeriod.company_id == company_id,
                    PayrollPeriod.period_year == yr,
                    PayrollPeriod.period_month == mo,
                    PayrollPeriod.status != "VOID",
                ).limit(1)
            )
        ).scalar_one_or_none()
        if existing is not None:
            await cls.log_job(
                session,
                company_id=company_id,
                job_name="auto_create_cycle",
                job_status="SKIPPED",
                records_processed=0,
                period_id=existing.id,
                details={"reason": "cycle_already_exists", "year": yr, "month": mo},
                actor_id=actor_id,
                actor_role=actor_role,
            )
            return {"created": False, "cycle_id": str(existing.id), "status": existing.status, "year": yr, "month": mo}

        cfg = await cls.get_settings(session, company_id)
        _, last_day = monthrange(yr, mo)
        pay_day = min(int(cfg.get("pay_day", 28)), last_day)
        cutoff_day = min(int(cfg.get("cutoff_day", 25)), last_day)
        period = PayrollPeriod(
            id=uuid.uuid4(),
            company_id=company_id,
            name=f"{date(yr, mo, 1).strftime('%B %Y')} Payroll",
            period_month=mo,
            period_year=yr,
            start_date=date(yr, mo, 1),
            end_date=date(yr, mo, last_day),
            processing_date=date(yr, mo, cutoff_day),
            payment_date=date(yr, mo, pay_day),
            pay_date=date(yr, mo, pay_day),
            status="OPEN",
            is_locked=False,
        )
        session.add(period)
        await session.flush()
        await cls.log_job(
            session,
            company_id=company_id,
            job_name="auto_create_cycle",
            job_status="SUCCESS",
            records_processed=1,
            period_id=period.id,
            details={"year": yr, "month": mo, "name": period.name},
            actor_id=actor_id,
            actor_role=actor_role,
            commit=False,
        )
        await session.commit()
        return {"created": True, "cycle_id": str(period.id), "status": "OPEN", "year": yr, "month": mo}

    @classmethod
    async def auto_sync_and_lock_attendance(
        cls,
        session: AsyncSession,
        company_id: uuid.UUID,
        period_id: uuid.UUID,
        *,
        lock_attendance: Optional[bool] = None,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: str = "system",
    ) -> dict[str, Any]:
        period = (
            await session.execute(
                select(PayrollPeriod).where(PayrollPeriod.id == period_id, PayrollPeriod.company_id == company_id)
            )
        ).scalar_one_or_none()
        if period is None:
            raise HTTPException(status_code=404, detail="Payroll period not found.")

        cfg = await cls.get_settings(session, company_id)
        should_lock = bool(cfg.get("auto_lock_attendance", False)) if lock_attendance is None else bool(lock_attendance)
        synced = 0
        errors: list[str] = []

        if cfg.get("auto_sync_overtime", True):
            try:
                from app.services.payroll.attendance_to_payroll_sync_service import AttendanceToPayrollSyncService
                sync_res = await AttendanceToPayrollSyncService.sync_period_attendance_to_payroll(
                    session=session,
                    company_id=company_id,
                    period_id=period_id,
                )
                if isinstance(sync_res, dict):
                    synced += int(sync_res.get("synced_count") or sync_res.get("variable_inputs_created") or 0)
            except Exception as exc:
                errors.append(f"attendance_sync_skipped: {exc}")

        if should_lock and period.attendance_locked_at is None:
            period.attendance_locked_at = datetime.now(timezone.utc)
            period.attendance_locked_by = actor_id

        job_status = "PARTIAL" if errors else "SUCCESS"
        await cls.log_job(
            session,
            company_id=company_id,
            job_name="auto_sync_and_lock_attendance",
            job_status=job_status,
            records_processed=synced,
            period_id=period.id,
            details={"locked": period.attendance_locked_at is not None, "warnings": errors},
            actor_id=actor_id,
            actor_role=actor_role,
            commit=False,
        )
        await session.commit()
        return {
            "cycle_id": str(period.id),
            "records_synced": synced,
            "attendance_locked": period.attendance_locked_at is not None,
            "warnings": errors,
        }

    @classmethod
    async def compute_readiness_reminders(
        cls,
        session: AsyncSession,
        company_id: uuid.UUID,
        *,
        period_id: Optional[uuid.UUID] = None,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: str = "system",
    ) -> dict[str, Any]:
        has_bank = exists(select(EmployeeBankAccount.id).where(EmployeeBankAccount.employee_id == Employee.id))
        has_comp = exists(
            select(Compensation.id).where(
                Compensation.employee_id == Employee.id,
                Compensation.status == "ACTIVE",
                Compensation.ctc_annual_paise > 0,
            )
        )
        has_sal = exists(
            select(SalaryStructure.id).where(
                SalaryStructure.employee_id == Employee.id,
                SalaryStructure.is_active == True,  # noqa: E712
                SalaryStructure.annual_ctc > 0,
            )
        )
        rows = (
            await session.execute(
                select(
                    Employee.id,
                    Employee.first_name,
                    Employee.last_name,
                    Employee.pan_number,
                    has_bank.label("has_bank"),
                    has_comp.label("has_comp"),
                    has_sal.label("has_sal"),
                ).where(
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,  # noqa: E712
                    Employee.is_active == True,  # noqa: E712
                    Employee.status == "ACTIVE",
                )
            )
        ).all()

        missing_pan: list[str] = []
        missing_bank: list[str] = []
        missing_salary: list[str] = []
        for eid, fname, lname, pan, hb, hc, hs in rows:
            if not (pan and str(pan).strip()):
                missing_pan.append(str(eid))
            if not hb:
                missing_bank.append(str(eid))
            if not hc and not hs:
                missing_salary.append(str(eid))

        stat_cfg = (
            await session.execute(
                select(StatutoryComplianceConfig.id).where(
                    or_(
                        StatutoryComplianceConfig.company_id == company_id,
                        StatutoryComplianceConfig.company_id.is_(None),
                    ),
                    StatutoryComplianceConfig.is_active == True,  # noqa: E712
                ).limit(1)
            )
        ).scalar_one_or_none()

        pending_leaves = int(
            (
                await session.execute(
                    select(func.count(LeaveRequest.id))
                    .join(Employee, LeaveRequest.employee_id == Employee.id)
                    .where(
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,  # noqa: E712
                        LeaveRequest.status == "PENDING",
                    )
                )
            ).scalar()
            or 0
        )

        affected_ids = sorted(set(missing_pan) | set(missing_bank) | set(missing_salary))
        summary = {
            "missing_pan_employee_ids": missing_pan,
            "missing_bank_employee_ids": missing_bank,
            "missing_salary_structure_employee_ids": missing_salary,
            "missing_statutory_config": stat_cfg is None,
            "pending_leave_requests": pending_leaves,
            "affected_employees_count": len(affected_ids),
            "total_reminders": len(affected_ids) + (1 if stat_cfg is None else 0) + (1 if pending_leaves > 0 else 0),
        }
        await cls.log_job(
            session,
            company_id=company_id,
            job_name="readiness_reminders",
            job_status="SUCCESS",
            records_processed=summary["total_reminders"],
            period_id=period_id,
            details=summary,
            actor_id=actor_id,
            actor_role=actor_role,
        )
        return summary

    @classmethod
    async def run_post_finalization_jobs(
        cls,
        session: AsyncSession,
        company_id: uuid.UUID,
        run_id: uuid.UUID,
        *,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = "system",
    ) -> dict[str, Any]:
        """Queue post-finalization tasks (never auto-disburses bank payouts)."""
        cfg = await cls.get_settings(session, company_id)
        queued = {
            "payslip_pdf_generation": bool(cfg.get("auto_post_finalize_payslips", True)),
            "payslip_email_notification": bool(cfg.get("auto_send_payslip_emails", False)),
            "statutory_export_pack_ready": bool(cfg.get("auto_post_finalize_statutory_pack", True)),
            "bank_payout_file_status": "READY" if cfg.get("auto_post_finalize_bank_file", True) else "SKIPPED",
            "auto_disbursed": False,
        }
        count = sum(
            1
            for k in ("payslip_pdf_generation", "statutory_export_pack_ready")
            if queued[k]
        ) + (1 if queued["bank_payout_file_status"] == "READY" else 0)
        await cls.log_job(
            session,
            company_id=company_id,
            job_name="post_finalization",
            job_status="SUCCESS",
            records_processed=count,
            period_id=run_id,
            details={"run_id": str(run_id), **queued},
            actor_id=actor_id,
            actor_role=actor_role,
        )
        return {"run_id": str(run_id), **queued}
