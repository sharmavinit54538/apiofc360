"""Roster API Routes - strict validation, lifecycle states, conflicts, revisions, and CSV import."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, File, Query, UploadFile, status
from sqlalchemy import String, and_, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.schemas.shift import (
    RosterBulkCreateRequest,
    RosterConflictCheckRequest,
    RosterEntryCreate,
    RosterEntryDecisionRequest,
    RosterEntryUpdate,
    RosterPlanArchiveRequest,
    RosterPlanCreateRequest,
    RosterPlanPublishRequest,
)
from app.attendance.services.roster_service import RosterService
from app.attendance.utils.timezone import company_today, get_company_tz, get_employee_tz
from app.core.exceptions import AppException
from app.core.rbac import (
    require_tenant_admin as require_admin,
    require_tenant_admin_or_manager as require_admin_or_manager,
    require_tenant_employee_or_above,
)
from app.db.database import get_db_session
from app.models.employee import Employee
from app.models.shift import Shift
from app.models.shift_plan import (
    EntryApprovalStatus,
    ShiftPlan,
    ShiftPlanEntry,
    ShiftPlanStatus,
    ShiftType,
)
from app.schemas.auth import APIResponse

router = APIRouter()


def _get_company_id(claims: dict) -> uuid.UUID:
    company_id_str = claims.get("company_id")
    if not company_id_str:
        raise AppException(
            message="Company context missing in user authentication claims.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    try:
        return uuid.UUID(str(company_id_str))
    except ValueError as exc:
        raise AppException(message="Invalid company ID in claims.", status_code=status.HTTP_403_FORBIDDEN) from exc


def _get_user_id(claims: dict) -> uuid.UUID:
    sub = claims.get("sub")
    if not sub:
        raise AppException(message="User ID missing in claims.", status_code=status.HTTP_403_FORBIDDEN)
    try:
        return uuid.UUID(str(sub))
    except ValueError as exc:
        raise AppException(message="Invalid user ID in claims.", status_code=status.HTTP_403_FORBIDDEN) from exc


def _get_role(claims: dict) -> str:
    return str(claims.get("role") or "").strip().lower()


async def _enforce_manager_scope_for_entry(
    db: AsyncSession, company_id: uuid.UUID, claims: dict, employee_id: uuid.UUID
) -> None:
    if _get_role(claims) != "manager":
        return
    user_id = _get_user_id(claims)
    mgr_emp_id = (
        await db.execute(
            select(Employee.id).where(
                Employee.user_id == user_id,
                Employee.company_id == company_id,
                Employee.is_deleted == False,
            )
        )
    ).scalar_one_or_none()
    target_emp = (
        await db.execute(
            select(Employee).where(
                Employee.id == employee_id,
                Employee.company_id == company_id,
                Employee.is_deleted == False,
            )
        )
    ).scalars().first()
    if (
        mgr_emp_id is None
        or target_emp is None
        or (target_emp.reporting_manager_id != mgr_emp_id and target_emp.manager_id != mgr_emp_id)
    ):
        raise AppException(
            message="Managers may only manage roster entries for their direct reports.",
            status_code=status.HTTP_403_FORBIDDEN,
        )


# Literal routes MUST be declared before /{roster_id}


@router.get(
    "/rosters/my",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get current employee's published and approved roster entries",
)
async def get_my_rosters(
    month: Optional[int] = Query(None, ge=1, le=12, description="Month (1-12)"),
    year: Optional[int] = Query(None, ge=2000, le=2100, description="Year"),
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Get published & approved roster entries for the authenticated employee using employee TZ."""
    user_id = _get_user_id(claims)
    company_id = _get_company_id(claims)

    employee = (
        await db.execute(
            select(Employee).where(
                Employee.user_id == user_id,
                Employee.company_id == company_id,
                Employee.is_deleted == False,
            )
        )
    ).scalars().first()
    if not employee:
        raise AppException(message="Employee not found", status_code=status.HTTP_404_NOT_FOUND)

    comp_tz = await get_company_tz(db, str(company_id))
    emp_tz = await get_employee_tz(db, employee, fallback_company_tz=comp_tz)
    today = company_today(emp_tz)
    target_month = month or today.month
    target_year = year or today.year

    start_date = date(target_year, target_month, 1)
    end_date = (
        date(target_year + 1, 1, 1) - timedelta(days=1)
        if target_month == 12
        else date(target_year, target_month + 1, 1) - timedelta(days=1)
    )

    stmt = (
        select(ShiftPlanEntry, ShiftPlan)
        .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
        .where(
            and_(
                ShiftPlanEntry.employee_id == employee.id,
                ShiftPlanEntry.company_id == company_id,
                ShiftPlanEntry.shift_date >= start_date,
                ShiftPlanEntry.shift_date <= end_date,
                cast(ShiftPlanEntry.approval_status, String) == EntryApprovalStatus.APPROVED.value,
                cast(ShiftPlan.status, String) == ShiftPlanStatus.PUBLISHED.value,
            )
        )
        .order_by(ShiftPlanEntry.shift_date.asc())
    )
    rows = (await db.execute(stmt)).all()

    shift_ids = {entry.shift_id for entry, _ in rows if entry.shift_id}
    shifts_map = (
        {
            s.id: s.name
            for s in (
                await db.execute(select(Shift).where(Shift.company_id == company_id, Shift.id.in_(shift_ids)))
            ).scalars().all()
        }
        if shift_ids
        else {}
    )

    items = []
    for entry, _plan in rows:
        is_off = entry.shift_type in (ShiftType.OFF, ShiftType.WEEKLY_OFF, ShiftType.HOLIDAY, ShiftType.LEAVE)
        items.append({
            "id": str(entry.id),
            "plan_id": str(entry.plan_id),
            "employee_id": str(employee.id),
            "employee_code": employee.employee_id,
            "employee_name": f"{employee.first_name} {employee.last_name}".strip(),
            "department": employee.department,
            "shift_date": entry.shift_date.isoformat(),
            "shift_type": entry.shift_type.value,
            "shift_name": shifts_map.get(entry.shift_id, entry.shift_type.value),
            "start_time": entry.start_time.strftime("%H:%M") if entry.start_time else None,
            "end_time": entry.end_time.strftime("%H:%M") if entry.end_time else None,
            "is_off": is_off,
            "work_location": entry.work_location,
            "notes": entry.notes,
        })

    return APIResponse[dict](
        success=True,
        message="Roster entries retrieved.",
        data={
            "month": target_month,
            "year": target_year,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "total": len(items),
            "items": items,
        },
        errors=None,
    )


# ── Roster Plan Lifecycle Endpoints ─────────────────────────────────────────


@router.get(
    "/rosters/plans",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List roster plans (DRAFT, PUBLISHED, ARCHIVED)",
    dependencies=[Depends(require_admin_or_manager)],
)
async def list_roster_plans(
    plan_status: Optional[str] = Query(None, alias="status", pattern=r"^(DRAFT|PUBLISHED|ARCHIVED)$"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    claims: Annotated[dict, Depends(require_admin_or_manager)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    items, total = await RosterService(db).list_plans(
        company_id, status_filter=plan_status, page=page, limit=limit
    )
    return APIResponse[dict](
        success=True,
        message="Roster plans retrieved.",
        data={"items": items, "total": total, "page": page, "limit": limit},
        errors=None,
    )


@router.post(
    "/rosters/plans",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Create a new DRAFT roster plan (Admin)",
    dependencies=[Depends(require_admin)],
)
async def create_roster_plan(
    payload: RosterPlanCreateRequest,
    claims: Annotated[dict, Depends(require_admin)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    svc = RosterService(db)
    plan = await svc.create_plan(
        company_id=company_id,
        created_by=_get_user_id(claims),
        name=payload.name,
        department=payload.department,
        plan_type=payload.plan_type,
        period_start=payload.period_start,
        period_end=payload.period_end,
        allow_split_shifts=payload.allow_split_shifts,
    )
    return APIResponse[dict](
        success=True,
        message="Draft roster plan created.",
        data=await svc.get_plan(plan.id, company_id),
        errors=None,
    )


@router.get(
    "/rosters/plans/{plan_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get roster plan details",
    dependencies=[Depends(require_admin_or_manager)],
)
async def get_roster_plan(
    plan_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_admin_or_manager)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    data = await RosterService(db).get_plan(plan_id, company_id)
    return APIResponse[dict](success=True, message="Roster plan retrieved.", data=data, errors=None)


@router.post(
    "/rosters/plans/{plan_id}/publish",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Publish a DRAFT roster plan after full conflict and payroll validation (Admin)",
    dependencies=[Depends(require_admin)],
)
async def publish_roster_plan(
    plan_id: uuid.UUID,
    payload: Optional[RosterPlanPublishRequest] = None,
    claims: Annotated[dict, Depends(require_admin)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    req = payload or RosterPlanPublishRequest()
    data = await RosterService(db).publish_plan(
        plan_id=plan_id,
        company_id=company_id,
        actor_id=_get_user_id(claims),
        expected_version=req.expected_version,
        auto_approve_pending=req.auto_approve_pending,
        notify_employees=req.notify_employees,
        reason=req.reason,
    )
    return APIResponse[dict](success=True, message="Roster plan published.", data=data, errors=None)


@router.post(
    "/rosters/plans/{plan_id}/archive",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Archive a roster plan and deactivate its published entries (Admin)",
    dependencies=[Depends(require_admin)],
)
async def archive_roster_plan(
    plan_id: uuid.UUID,
    payload: Optional[RosterPlanArchiveRequest] = None,
    claims: Annotated[dict, Depends(require_admin)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    req = payload or RosterPlanArchiveRequest()
    data = await RosterService(db).archive_plan(
        plan_id=plan_id,
        company_id=company_id,
        actor_id=_get_user_id(claims),
        expected_version=req.expected_version,
        reason=req.reason,
    )
    return APIResponse[dict](success=True, message="Roster plan archived.", data=data, errors=None)


@router.get(
    "/rosters/plans/{plan_id}/revisions",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List revision history for a roster plan",
    dependencies=[Depends(require_admin_or_manager)],
)
async def get_roster_plan_revisions(
    plan_id: uuid.UUID,
    limit: int = Query(50, ge=1, le=200),
    claims: Annotated[dict, Depends(require_admin_or_manager)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    items = await RosterService(db).list_revisions(company_id, plan_id=plan_id, limit=limit)
    return APIResponse[dict](
        success=True,
        message="Plan revisions retrieved.",
        data={"plan_id": str(plan_id), "total": len(items), "items": items},
        errors=None,
    )


@router.post(
    "/rosters/validate-conflicts",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Pre-validate roster assignment conflicts (duplicate, overnight, holiday, weekly-off, leave, payroll lock)",
    dependencies=[Depends(require_admin_or_manager)],
)
async def validate_roster_conflicts(
    payload: RosterConflictCheckRequest,
    claims: Annotated[dict, Depends(require_admin_or_manager)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    data = await RosterService(db).validate_single_conflicts(
        company_id=company_id,
        employee_id=payload.employee_id,
        shift_date=payload.shift_date,
        shift_id=payload.shift_id,
        shift_type=payload.shift_type,
        start_time=payload.start_time,
        end_time=payload.end_time,
        exclude_entry_id=payload.exclude_entry_id,
    )
    return APIResponse[dict](success=True, message="Conflict check completed.", data=data, errors=None)


# ── Roster Entry Endpoints ───────────────────────────────────────────────────


@router.get(
    "/rosters",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List roster entries with pagination and filters (Admin and Managers)",
    dependencies=[Depends(require_admin_or_manager)],
)
async def list_rosters(
    start_date: Optional[date] = Query(None, description="Start date (defaults to first day of current month)"),
    end_date: Optional[date] = Query(None, description="End date (defaults to last day of current month)"),
    employee_id: Optional[uuid.UUID] = Query(None),
    department: Optional[str] = Query(None, max_length=100),
    shift_type: Optional[str] = Query(None, max_length=30),
    plan_id: Optional[uuid.UUID] = Query(None),
    approval_status: Optional[str] = Query(None, pattern=r"^(PENDING|APPROVED|REJECTED)$"),
    plan_status: Optional[str] = Query(None, pattern=r"^(DRAFT|PUBLISHED|ARCHIVED)$"),
    include_drafts: bool = Query(False),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    claims: Annotated[dict, Depends(require_admin_or_manager)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """List roster entries using company timezone defaults and zero N+1 queries."""
    company_id = _get_company_id(claims)
    tz = await get_company_tz(db, str(company_id))
    today = company_today(tz)
    s_date = start_date or date(today.year, today.month, 1)
    if end_date is None:
        e_date = (
            date(today.year + 1, 1, 1) - timedelta(days=1)
            if today.month == 12
            else date(today.year, today.month + 1, 1) - timedelta(days=1)
        )
    else:
        e_date = end_date
    if s_date > e_date:
        s_date, e_date = e_date, s_date

    items, total = await RosterService(db).list_entries(
        company_id=company_id,
        date_from=s_date,
        date_to=e_date,
        department=department,
        employee_id=employee_id,
        shift_type=shift_type,
        plan_id=plan_id,
        approval_status=approval_status,
        plan_status=plan_status,
        include_drafts=include_drafts,
        page=page,
        limit=limit,
    )
    return APIResponse[dict](
        success=True,
        message="Roster entries retrieved.",
        data={
            "start_date": s_date.isoformat(),
            "end_date": e_date.isoformat(),
            "page": page,
            "limit": limit,
            "total": total,
            "items": items,
        },
        errors=None,
    )


@router.post(
    "/rosters",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Create a roster entry with strict validation and conflict detection (Admin)",
    dependencies=[Depends(require_admin)],
)
async def create_roster_entry(
    payload: RosterEntryCreate,
    claims: Annotated[dict, Depends(require_admin)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Create a roster entry (defaults to DRAFT/PENDING; returns 409 on conflict/duplicate)."""
    company_id = _get_company_id(claims)
    data = await RosterService(db).create_entry(
        company_id=company_id,
        actor_id=_get_user_id(claims),
        employee_id=payload.employee_id,
        shift_date=payload.shift_date,
        plan_id=payload.plan_id,
        shift_id=payload.shift_id,
        shift_type=payload.shift_type,
        start_time=payload.start_time,
        end_time=payload.end_time,
        break_duration_minutes=payload.break_duration_minutes,
        work_location=payload.work_location,
        notes=payload.notes,
        override_conflict=payload.override_conflict,
        override_reason=payload.override_reason,
        publish_immediately=payload.publish_immediately,
        replace_existing=payload.replace_existing,
        actor_role=_get_role(claims),
    )
    return APIResponse[dict](
        success=True,
        message="Roster entry created.",
        data=data,
        errors=None,
    )


@router.post(
    "/rosters/bulk",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Transactional bulk roster creation (Admin)",
    dependencies=[Depends(require_admin)],
)
async def bulk_create_rosters(
    payload: RosterBulkCreateRequest,
    claims: Annotated[dict, Depends(require_admin)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Bulk create roster entries atomically (or with explicit partial_mode), validating all conflicts."""
    company_id = _get_company_id(claims)
    res = await RosterService(db).bulk_create_entries(
        company_id=company_id,
        actor_id=_get_user_id(claims),
        employee_ids=payload.employee_ids,
        dates=payload.dates,
        start_date=payload.start_date,
        end_date=payload.end_date,
        plan_id=payload.plan_id,
        shift_id=payload.shift_id,
        shift_type=payload.shift_type,
        start_time=payload.start_time,
        end_time=payload.end_time,
        break_duration_minutes=payload.break_duration_minutes,
        work_location=payload.work_location,
        notes=payload.notes,
        override_conflict=payload.override_conflict,
        override_reason=payload.override_reason,
        replace_existing=payload.replace_existing,
        publish_immediately=payload.publish_immediately,
        partial_mode=payload.partial_mode,
        actor_role=_get_role(claims),
    )
    return APIResponse[dict](
        success=True,
        message=f"Bulk roster operation completed: {res['created']} created, {res['updated']} updated, {res['failed']} failed.",
        data=res,
        errors=None,
    )


@router.post(
    "/rosters/import-csv",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Import roster entries from validated CSV file (Admin)",
    dependencies=[Depends(require_admin)],
)
async def import_rosters_csv(
    file: UploadFile = File(...),
    plan_id: Optional[uuid.UUID] = Query(None),
    replace_existing: bool = Query(False),
    publish_immediately: bool = Query(False),
    partial_mode: bool = Query(False),
    claims: Annotated[dict, Depends(require_admin)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    res = await RosterService(db).import_csv(
        company_id=company_id,
        actor_id=_get_user_id(claims),
        file=file,
        plan_id=plan_id,
        replace_existing=replace_existing,
        publish_immediately=publish_immediately,
        partial_mode=partial_mode,
        actor_role=_get_role(claims),
    )
    return APIResponse[dict](
        success=True,
        message=f"CSV import completed: {res['created']} created, {res['updated']} updated, {res['failed']} failed.",
        data=res,
        errors=None,
    )


@router.get(
    "/rosters/{roster_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get roster entry by ID (Admin and Managers)",
    dependencies=[Depends(require_admin_or_manager)],
)
async def get_roster_entry(
    roster_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_admin_or_manager)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    data = await RosterService(db).get_entry_detail(roster_id, company_id)
    return APIResponse[dict](success=True, message="Roster entry retrieved.", data=data, errors=None)


@router.put(
    "/rosters/{roster_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Update roster entry with optimistic locking and conflict checks (Admin and Managers)",
    dependencies=[Depends(require_admin_or_manager)],
)
async def update_roster_entry(
    roster_id: uuid.UUID,
    payload: RosterEntryUpdate,
    claims: Annotated[dict, Depends(require_admin_or_manager)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    svc = RosterService(db)
    existing = await svc.get_entry_detail(roster_id, company_id)
    await _enforce_manager_scope_for_entry(db, company_id, claims, uuid.UUID(existing["employee_id"]))

    data = await svc.update_entry(
        entry_id=roster_id,
        company_id=company_id,
        actor_id=_get_user_id(claims),
        shift_date=payload.shift_date,
        shift_id=payload.shift_id,
        shift_type=payload.shift_type,
        start_time=payload.start_time,
        end_time=payload.end_time,
        break_duration_minutes=payload.break_duration_minutes,
        work_location=payload.work_location,
        notes=payload.notes,
        expected_version=payload.expected_version,
        override_conflict=payload.override_conflict,
        override_reason=payload.override_reason,
        reason=payload.reason,
        fields_set=set(payload.model_fields_set),
    )
    return APIResponse[dict](success=True, message="Roster entry updated.", data=data, errors=None)


@router.patch(
    "/rosters/{roster_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Partially update roster entry (Admin and Managers)",
    dependencies=[Depends(require_admin_or_manager)],
)
async def patch_roster_entry(
    roster_id: uuid.UUID,
    payload: RosterEntryUpdate,
    claims: Annotated[dict, Depends(require_admin_or_manager)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    return await update_roster_entry(roster_id, payload, claims, db)


@router.post(
    "/rosters/{roster_id}/approve",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Approve a pending/rejected roster entry (Admin or reporting Manager)",
    dependencies=[Depends(require_admin_or_manager)],
)
async def approve_roster_entry(
    roster_id: uuid.UUID,
    payload: Optional[RosterEntryDecisionRequest] = None,
    claims: Annotated[dict, Depends(require_admin_or_manager)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    req = payload or RosterEntryDecisionRequest()
    data = await RosterService(db).approve_entry(
        entry_id=roster_id,
        company_id=company_id,
        reviewer_id=_get_user_id(claims),
        reviewer_role=_get_role(claims),
        note=req.note,
        override_conflict=req.override_conflict,
        override_reason=req.override_reason,
        expected_version=req.expected_version,
    )
    return APIResponse[dict](success=True, message="Roster entry approved.", data=data, errors=None)


@router.post(
    "/rosters/{roster_id}/reject",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Reject a roster entry (Admin or reporting Manager)",
    dependencies=[Depends(require_admin_or_manager)],
)
async def reject_roster_entry(
    roster_id: uuid.UUID,
    payload: RosterEntryDecisionRequest,
    claims: Annotated[dict, Depends(require_admin_or_manager)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    if not (payload.note and payload.note.strip()):
        raise AppException(message="Rejection reason (note) is required.", status_code=400)
    company_id = _get_company_id(claims)
    data = await RosterService(db).reject_entry(
        entry_id=roster_id,
        company_id=company_id,
        reviewer_id=_get_user_id(claims),
        reason=payload.note.strip(),
        reviewer_role=_get_role(claims),
        expected_version=payload.expected_version,
    )
    return APIResponse[dict](success=True, message="Roster entry rejected.", data=data, errors=None)


@router.get(
    "/rosters/{roster_id}/revisions",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List revision history for a specific roster entry",
    dependencies=[Depends(require_admin_or_manager)],
)
async def get_roster_entry_revisions(
    roster_id: uuid.UUID,
    limit: int = Query(50, ge=1, le=200),
    claims: Annotated[dict, Depends(require_admin_or_manager)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    svc = RosterService(db)
    await svc.get_entry_detail(roster_id, company_id)
    items = await svc.list_revisions(company_id, entry_id=roster_id, limit=limit)
    return APIResponse[dict](
        success=True,
        message="Entry revisions retrieved.",
        data={"entry_id": str(roster_id), "total": len(items), "items": items},
        errors=None,
    )


@router.delete(
    "/rosters/{roster_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Delete roster entry (Admin and Managers)",
    dependencies=[Depends(require_admin_or_manager)],
)
async def delete_roster_entry(
    roster_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_admin_or_manager)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    svc = RosterService(db)
    existing = await svc.get_entry_detail(roster_id, company_id)
    await _enforce_manager_scope_for_entry(db, company_id, claims, uuid.UUID(existing["employee_id"]))
    await svc.delete_entry(roster_id, company_id, actor_id=_get_user_id(claims))
    return APIResponse[dict](
        success=True,
        message="Roster entry deleted.",
        data={"deleted": True},
        errors=None,
    )
