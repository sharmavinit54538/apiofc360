"""Payroll v2 Automation settings & audit log endpoints (/api/v2/payroll/automation/*)."""

from __future__ import annotations

import uuid
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.dependencies import Claims
from app.api.payroll.permissions import (
    PAYROLL_SALARY_MANAGE,
    PAYROLL_SETTINGS_MANAGE,
    _require_payroll_permission,
    _require_tenant_id,
    _role,
    _uid,
)
from app.db.database import get_db_session
from app.services.payroll.automation_service import PayrollAutomationService

router = APIRouter(prefix="/automation", tags=["Payroll v2 - Automation"])


def _ok(data: Any, message: str = "Operation successful") -> dict[str, Any]:
    return {"success": True, "data": data, "message": message}


@router.get("/settings", summary="Get payroll automation settings")
async def get_automation_settings(
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)
    data = await PayrollAutomationService.get_settings(db, company_id=company_id)
    return _ok(data, "Payroll automation settings retrieved successfully")


@router.put("/settings", summary="Update payroll automation settings")
async def update_automation_settings(
    payload: dict[str, Any],
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)
    data = await PayrollAutomationService.update_settings(
        db,
        company_id=company_id,
        payload=payload or {},
        actor_id=_uid(claims),
        actor_role=_role(claims),
    )
    return _ok(data, "Payroll automation settings updated successfully")


@router.get("/logs", summary="List paginated payroll automation job history")
async def list_automation_logs(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    job_name: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)
    data = await PayrollAutomationService.list_logs(
        db,
        company_id=company_id,
        page=page,
        limit=limit,
        job_name=job_name,
        status_filter=status,
    )
    return _ok(data, "Payroll automation logs retrieved successfully")


@router.post("/jobs/{job_name}/run", summary="Manually trigger a payroll automation job (never auto-approves/finalizes)")
async def run_automation_job(
    job_name: str,
    payload: Optional[dict[str, Any]] = None,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)
    body = payload or {}
    actor_id = _uid(claims)
    actor_role = _role(claims)
    name = job_name.strip().lower()

    if name == "auto_create_cycle":
        res = await PayrollAutomationService.auto_create_monthly_cycle(
            db,
            company_id=company_id,
            target_year=body.get("year"),
            target_month=body.get("month"),
            actor_id=actor_id,
            actor_role=actor_role or "hr_admin",
        )
    elif name == "sync_and_lock":
        raw_pid = body.get("period_id") or body.get("periodId")
        if not raw_pid:
            raise HTTPException(status_code=422, detail="period_id is required.")
        res = await PayrollAutomationService.auto_sync_and_lock_attendance(
            db,
            company_id=company_id,
            period_id=uuid.UUID(str(raw_pid)),
            lock_attendance=body.get("lock_attendance"),
            actor_id=actor_id,
            actor_role=actor_role or "hr_admin",
        )
    elif name == "readiness_reminders":
        raw_pid = body.get("period_id") or body.get("periodId")
        res = await PayrollAutomationService.compute_readiness_reminders(
            db,
            company_id=company_id,
            period_id=uuid.UUID(str(raw_pid)) if raw_pid else None,
            actor_id=actor_id,
            actor_role=actor_role or "hr_admin",
        )
    elif name == "post_finalization":
        raw_rid = body.get("run_id") or body.get("runId")
        if not raw_rid:
            raise HTTPException(status_code=422, detail="run_id is required.")
        res = await PayrollAutomationService.run_post_finalization_jobs(
            db,
            company_id=company_id,
            run_id=uuid.UUID(str(raw_rid)),
            actor_id=actor_id,
            actor_role=actor_role or "hr_admin",
        )
    else:
        raise HTTPException(status_code=404, detail=f"Unknown automation job '{job_name}'.")
    return _ok(res, f"Automation job '{job_name}' executed.")
