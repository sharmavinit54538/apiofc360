"""Payroll Cycles router for Payroll v2 (operates on canonical PayrollPeriod)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Optional
from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.dependencies import Claims
from app.api.payroll.permissions import (
    PAYROLL_CALCULATE,
    PAYROLL_FINALIZE,
    PAYROLL_LOCK_ATTENDANCE,
    PAYROLL_PROCESS,
    PAYROLL_READ,
    PAYROLL_SETTINGS_MANAGE,
    PAYROLL_UNLOCK_ATTENDANCE,
    _require_payroll_permission,
    _require_tenant_id,
    _role,
    _uid,
)
from app.db.database import get_db_session
from app.schemas.payroll_v2.cycles import PayrollCycleActionRequest, PayrollCycleCreateRequest, PayrollCycleLockRequest
from app.schemas.payroll_v2.periods import PayrollPeriodResponse
from app.services.payroll.cycle_service import PayrollCycleService

router = APIRouter(tags=["Payroll v2 - Cycles"])


def _ok(data: Any, message: str = "Operation successful") -> dict[str, Any]:
    return {"success": True, "data": data, "message": message}


def _period_dict(p, *, employee_count: int | None = None) -> dict[str, Any]:
    """Convert PayrollPeriod to dict matching frontend expectations."""
    now = datetime.now(timezone.utc)
    data = {
        "id": str(p.id),
        "company_id": str(p.company_id) if p.company_id else None,
        "name": p.name,
        "frequency": "MONTHLY",  # Fixed for now
        "period_month": p.period_month,
        "period_year": p.period_year,
        "status": p.status,
        "start_date": str(p.start_date) if p.start_date else None,
        "end_date": str(p.end_date) if p.end_date else None,
        "processing_date": str(p.processing_date) if p.processing_date else None,
        "payment_date": str(p.payment_date) if p.payment_date else None,
        "pay_date": str(p.pay_date) if p.pay_date else None,
        "is_current": bool(p.period_month == now.month and p.period_year == now.year and p.status != "VOID"),
        "is_locked": p.is_locked,
        "regularisation_deadline": p.regularisation_deadline.isoformat() if getattr(p, "regularisation_deadline", None) else None,
        "attendance_locked_at": p.attendance_locked_at.isoformat() if getattr(p, "attendance_locked_at", None) else None,
        "attendance_locked_by": str(p.attendance_locked_by) if getattr(p, "attendance_locked_by", None) else None,
        "unlock_reason": getattr(p, "unlock_reason", None),
        "remarks": p.remarks,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }
    if employee_count is not None:
        data["employee_count"] = employee_count
    return data


async def _cycle_employee_counts(
    db: AsyncSession,
    company_id: uuid.UUID,
    periods: list[Any],
) -> dict[uuid.UUID, int]:
    """Return eligible/included employee_count per cycle (latest active run count, else company active employees)."""
    if not periods:
        return {}
    from sqlalchemy import func, select
    from app.models.employee import Employee
    from app.models.payroll import PayrollRun

    counts: dict[uuid.UUID, int] = {}
    period_ids = [p.id for p in periods if getattr(p, "id", None) is not None]
    if period_ids:
        try:
            run_rows = (
                await db.execute(
                    select(PayrollRun.period_id, PayrollRun.total_employees)
                    .where(
                        PayrollRun.company_id == company_id,
                        PayrollRun.period_id.in_(period_ids),
                        PayrollRun.status.notin_(("CANCELLED", "VOID", "REJECTED")),
                    )
                    .order_by(PayrollRun.created_at.desc())
                )
            ).all()
            for pid, emp_cnt in run_rows:
                if pid not in counts and emp_cnt is not None and int(emp_cnt) > 0:
                    counts[pid] = int(emp_cnt)
        except Exception:
            pass

    if len(counts) < len(period_ids):
        try:
            active_emp_count = int(
                (
                    await db.execute(
                        select(func.count(Employee.id)).where(
                            Employee.company_id == company_id,
                            Employee.is_deleted == False,  # noqa: E712
                            Employee.is_active == True,  # noqa: E712
                            Employee.status == "ACTIVE",
                        )
                    )
                ).scalar()
                or 0
            )
        except Exception:
            active_emp_count = 0
        for pid in period_ids:
            counts.setdefault(pid, active_emp_count)

    return counts


# GET /api/v2/payroll/cycles
@router.get("/cycles", summary="List payroll periods")
async def list_payroll_cycles(
    status: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    year: Optional[int] = Query(None),
    month: Optional[int] = Query(None, ge=1, le=12),
    search: Optional[str] = Query(None),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ)
    c_uuid = _require_tenant_id(claims)
    res = await PayrollCycleService.list_cycles(
        db,
        company_id=c_uuid,
        status_filter=status,
        year=year,
        month=month,
        search=search,
        page=page,
        page_size=page_size,
    )
    emp_counts = await _cycle_employee_counts(db, c_uuid, res["items"])
    items = [_period_dict(c, employee_count=emp_counts.get(c.id, 0)) for c in res["items"]]
    return _ok({"items": items, "total": res["total"], "page": res["page"], "page_size": res["page_size"]}, "Payroll periods retrieved successfully")


# GET /api/v2/payroll/cycles/active (registered BEFORE /cycles/{cycleId})
@router.get("/cycles/active", summary="Resolve current active payroll period (returns null if none)")
async def get_active_payroll_cycle(
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ)
    c_uuid = _require_tenant_id(claims)
    cycle = await PayrollCycleService.get_active_cycle(db, company_id=c_uuid)
    if cycle is None:
        return _ok(None, "No active payroll period found.")
    return _ok(_period_dict(cycle), "Active payroll period retrieved successfully")


# POST /api/v2/payroll/cycles
@router.post("/cycles", status_code=status.HTTP_201_CREATED, summary="Create new payroll period")
async def create_payroll_cycle(
    payload: PayrollCycleCreateRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_CALCULATE, PAYROLL_PROCESS, PAYROLL_SETTINGS_MANAGE)
    c_uuid = _require_tenant_id(claims)
    user_id = _uid(claims)
    user_role = _role(claims)
    cycle = await PayrollCycleService.create_cycle(
        session=db,
        company_id=c_uuid,
        name=payload.name,
        frequency=payload.frequency,
        period_month=payload.period_month,
        period_year=payload.period_year,
        start_date=payload.start_date,
        end_date=payload.end_date,
        processing_date=payload.processing_date,
        payment_date=payload.payment_date,
        regularisation_deadline=payload.regularisation_deadline,
        remarks=payload.remarks,
        user_id=user_id,
        user_role=user_role,
    )
    return _ok(_period_dict(cycle), "Payroll period created successfully")


# GET /api/v2/payroll/cycles/{cycleId}
@router.get("/cycles/{cycleId}", summary="Get payroll period details")
async def get_payroll_cycle(
    cycleId: uuid.UUID,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ)
    c_uuid = _require_tenant_id(claims)
    cycle = await PayrollCycleService.get_cycle(db, cycleId, company_id=c_uuid)
    return _ok(_period_dict(cycle), "Payroll period retrieved successfully")


@router.post("/cycles/{cycleId}/lock-attendance", summary="Lock attendance for a payroll period")
@router.post("/cycles/{cycleId}/attendance-lock", summary="Lock attendance for a payroll period (alias)")
async def lock_attendance_v2(
    cycleId: uuid.UUID,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_LOCK_ATTENDANCE)
    c_uuid = _require_tenant_id(claims)
    cycle = await PayrollCycleService.lock_attendance(
        db, cycleId, user_id=_uid(claims), user_role=_role(claims),
        company_id=c_uuid,
    )
    return _ok(_period_dict(cycle), "Attendance locked and payroll inputs synchronised successfully")


@router.post("/cycles/{cycleId}/unlock-attendance", summary="Unlock attendance with an audit reason")
@router.post("/cycles/{cycleId}/attendance-unlock", summary="Unlock attendance with an audit reason (alias)")
async def unlock_attendance_v2(
    cycleId: uuid.UUID,
    payload: PayrollCycleActionRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_UNLOCK_ATTENDANCE)
    c_uuid = _require_tenant_id(claims)
    cycle = await PayrollCycleService.unlock_attendance(
        db, cycleId, reason=payload.reason, user_id=_uid(claims), user_role=_role(claims),
        company_id=c_uuid,
    )
    return _ok(_period_dict(cycle), "Attendance unlocked and reason recorded in payroll audit")


# POST /api/v2/payroll/cycles/{cycleId}/lock
@router.post("/cycles/{cycleId}/lock", summary="Lock a payroll period")
async def lock_payroll_cycle(
    cycleId: uuid.UUID,
    payload: Optional[PayrollCycleLockRequest] = None,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FINALIZE, PAYROLL_SETTINGS_MANAGE)
    c_uuid = _require_tenant_id(claims)
    user_id = _uid(claims)
    user_role = _role(claims)
    cycle = await PayrollCycleService.lock_cycle(
        session=db,
        cycle_id=cycleId,
        user_id=user_id,
        user_role=user_role,
        company_id=c_uuid,
        reason=payload.reason if payload else None,
    )
    return _ok(_period_dict(cycle), f"Payroll period '{cycle.name}' locked successfully")


# POST /api/v2/payroll/cycles/{cycleId}/reopen
@router.post("/cycles/{cycleId}/reopen", summary="Reopen a payroll period")
async def reopen_payroll_cycle(
    cycleId: uuid.UUID,
    payload: PayrollCycleActionRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FINALIZE, PAYROLL_SETTINGS_MANAGE)
    c_uuid = _require_tenant_id(claims)
    user_id = _uid(claims)
    user_role = _role(claims)
    cycle = await PayrollCycleService.reopen_cycle(
        session=db,
        cycle_id=cycleId,
        reason=payload.reason,
        user_id=user_id,
        user_role=user_role,
        company_id=c_uuid,
    )
    return _ok(_period_dict(cycle), f"Payroll period '{cycle.name}' reopened successfully")


# POST /api/v2/payroll/cycles/{cycleId}/void
@router.post("/cycles/{cycleId}/void", summary="Void a payroll period")
async def void_payroll_cycle(
    cycleId: uuid.UUID,
    payload: PayrollCycleActionRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FINALIZE, PAYROLL_SETTINGS_MANAGE)
    c_uuid = _require_tenant_id(claims)
    user_id = _uid(claims)
    user_role = _role(claims)
    cycle = await PayrollCycleService.void_cycle(
        session=db,
        cycle_id=cycleId,
        reason=payload.reason,
        user_id=user_id,
        user_role=user_role,
        company_id=c_uuid,
    )
    return _ok(_period_dict(cycle), f"Payroll period '{cycle.name}' marked as VOID")


@router.put("/cycles/{cycleId}", summary="Update an open payroll period")
@router.patch("/cycles/{cycleId}", summary="Partially update an open payroll period")
async def update_payroll_cycle(
    cycleId: uuid.UUID,
    payload: dict[str, Any],
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_CALCULATE, PAYROLL_PROCESS, PAYROLL_SETTINGS_MANAGE)
    c_uuid = _require_tenant_id(claims)
    cycle = await PayrollCycleService.update_cycle(
        db,
        cycleId,
        payload,
        company_id=c_uuid,
        user_id=_uid(claims),
        user_role=_role(claims),
    )
    return _ok(_period_dict(cycle), "Payroll period updated successfully")


@router.post("/cycles/{cycleId}/close", summary="Close a completed payroll period")
async def close_payroll_cycle(
    cycleId: uuid.UUID,
    payload: Optional[PayrollCycleLockRequest] = None,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FINALIZE, PAYROLL_SETTINGS_MANAGE)
    c_uuid = _require_tenant_id(claims)
    reason = (payload.reason if payload and payload.reason else None) or "Payroll period closed"
    cycle = await PayrollCycleService.close_cycle(
        db,
        cycleId,
        company_id=c_uuid,
        reason=reason,
        user_id=_uid(claims),
        user_role=_role(claims),
    )
    return _ok(_period_dict(cycle), f"Payroll period '{cycle.name}' closed successfully")


@router.delete("/cycles/{cycleId}", summary="Delete an unused open payroll period")
async def delete_payroll_cycle(
    cycleId: uuid.UUID,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE, PAYROLL_FINALIZE)
    c_uuid = _require_tenant_id(claims)
    res = await PayrollCycleService.delete_cycle(
        db,
        cycleId,
        company_id=c_uuid,
        user_id=_uid(claims),
        user_role=_role(claims),
    )
    return _ok(res, "Payroll period deleted successfully")


@router.post("/periods/{periodId}/sync-inputs", summary="Idempotently sync attendance, leave, timesheets, and approved expenses")
@router.post("/cycles/{cycleId}/sync-inputs", include_in_schema=False)
async def sync_payroll_period_inputs_v2(
    periodId: Optional[uuid.UUID] = None,
    cycleId: Optional[uuid.UUID] = None,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    from app.services.payroll.attendance_to_payroll_sync_service import AttendanceToPayrollSyncService
    _require_payroll_permission(claims, PAYROLL_CALCULATE, PAYROLL_PROCESS)
    c_uuid = _require_tenant_id(claims)
    target_id = periodId or cycleId
    if target_id is None:
        raise HTTPException(status_code=422, detail="periodId is required.")
    period = await PayrollCycleService.get_cycle(db, target_id, company_id=c_uuid)
    try:
        res = await AttendanceToPayrollSyncService.sync_period_inputs(db, period, commit=True)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _ok(res, "Payroll inputs synchronized idempotently")
