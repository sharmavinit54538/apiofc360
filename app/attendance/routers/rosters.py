"""Roster API Routes - strict validation, lifecycle states, conflicts, revisions, and CSV import."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, File, Query, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.schemas.shift import (
    RosterBulkCreateRequest,
    RosterConflictCheckRequest,
    RosterEntryCreate,
    RosterEntryDecisionRequest,
    RosterEntryUpdate,
    RosterPermissionsUpdateRequest,
    RosterPlanArchiveRequest,
    RosterPlanCreateRequest,
    RosterPlanLifecycleReasonRequiredRequest,
    RosterPlanLifecycleRequest,
    RosterPlanPublishRequest,
    RosterPolicyUpsertRequest,
    RosterTemplateCreateRequest,
    RosterTemplateGenerateRequest,
    ShiftRotationAssignRequest,
    ShiftRotationGenerateRequest,
    ShiftRotationPatternCreateRequest,
    ShiftSwapCreateRequest,
    ShiftSwapDecisionRequest,
    ShiftSwapPeerConsentRequest,
    ShiftSwapRejectRequest,
    StaffingEvaluateRequest,
    StaffingRuleCreateRequest,
    WeeklyOffScheduleCreateRequest,
)
from app.attendance.services.roster_compliance_service import (
    RosterComplianceEngine,
    RosterTemplateService,
    ShiftRotationService,
    ShiftSwapService,
    enqueue_roster_notification,
    get_effective_roster_policy,
    record_roster_audit,
)
from app.attendance.services.roster_rbac import (
    ALL_ROSTER_PERMISSIONS,
    ROSTER_AUDIT_READ,
    ROSTER_DASHBOARD_READ,
    ROSTER_ENTRY_APPROVE,
    ROSTER_ENTRY_BULK,
    ROSTER_ENTRY_WRITE,
    ROSTER_EXPORT,
    ROSTER_PERMISSIONS_MANAGE,
    ROSTER_PLAN_APPROVE,
    ROSTER_PLAN_ARCHIVE,
    ROSTER_PLAN_CREATE,
    ROSTER_PLAN_LOCK,
    ROSTER_PLAN_PUBLISH,
    ROSTER_PLAN_READ,
    ROSTER_PLAN_REVISE,
    ROSTER_PLAN_SUBMIT,
    ROSTER_PLAN_UNLOCK,
    ROSTER_POLICY_MANAGE,
    ROSTER_ROTATION_MANAGE,
    ROSTER_SCHEDULE_SELF,
    ROSTER_STAFFING_MANAGE,
    ROSTER_SWAP_APPROVE,
    ROSTER_SWAP_SELF,
    ROSTER_TEMPLATE_MANAGE,
    ROSTER_WEEKLY_OFF_MANAGE,
    assert_manager_team_scope,
    canonical_roster_role,
    extract_verified_tenant_context,
    get_authorized_manager_employee_ids,
    is_org_wide_roster_operator,
    require_roster_permission,
)
from app.attendance.services.roster_service import RosterService
from app.attendance.utils.timezone import company_today, get_company_tz, get_employee_tz
from app.core.exceptions import AppException
from app.db.database import get_db_session
from app.models.company import Company
from app.models.employee import Employee
from app.models.roster_domain import (
    DEFAULT_SHIFT_PRECEDENCE,
    EmployeeWeeklyOffSchedule,
    RosterAuditLog,
    RosterPolicy,
    RosterStaffingRule,
    RosterTemplate,
    RosterTemplateVersion,
    ShiftRotationAssignment,
    ShiftRotationPattern,
    ShiftSwapRequest,
)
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

require_roster_self = require_roster_permission(ROSTER_SCHEDULE_SELF)
require_plan_read = require_roster_permission(ROSTER_PLAN_READ)
require_plan_create = require_roster_permission(ROSTER_PLAN_CREATE)
require_plan_submit = require_roster_permission(ROSTER_PLAN_SUBMIT)
require_plan_approve = require_roster_permission(ROSTER_PLAN_APPROVE)
require_plan_publish = require_roster_permission(ROSTER_PLAN_PUBLISH)
require_plan_lock = require_roster_permission(ROSTER_PLAN_LOCK)
require_plan_unlock = require_roster_permission(ROSTER_PLAN_UNLOCK)
require_plan_revise = require_roster_permission(ROSTER_PLAN_REVISE)
require_plan_archive = require_roster_permission(ROSTER_PLAN_ARCHIVE)
require_entry_write = require_roster_permission(ROSTER_ENTRY_WRITE)
require_entry_bulk = require_roster_permission(ROSTER_ENTRY_BULK)
require_entry_approve = require_roster_permission(ROSTER_ENTRY_APPROVE)
require_dashboard_read = require_roster_permission(ROSTER_DASHBOARD_READ)
require_policy_manage = require_roster_permission(ROSTER_POLICY_MANAGE)
require_permissions_manage = require_roster_permission(ROSTER_PERMISSIONS_MANAGE)
require_weekly_off_manage = require_roster_permission(ROSTER_WEEKLY_OFF_MANAGE)
require_staffing_manage = require_roster_permission(ROSTER_STAFFING_MANAGE)
require_swap_self = require_roster_permission(ROSTER_SWAP_SELF)
require_swap_approve = require_roster_permission(ROSTER_SWAP_APPROVE)
require_rotation_manage = require_roster_permission(ROSTER_ROTATION_MANAGE)
require_template_manage = require_roster_permission(ROSTER_TEMPLATE_MANAGE)
require_audit_read = require_roster_permission(ROSTER_AUDIT_READ)
require_export = require_roster_permission(ROSTER_EXPORT)


def _get_company_id(claims: dict) -> uuid.UUID:
    _, company_id, _ = extract_verified_tenant_context(claims)
    return company_id


def _get_user_id(claims: dict) -> uuid.UUID:
    user_id, _, _ = extract_verified_tenant_context(claims)
    return user_id


def _get_role(claims: dict) -> str:
    return canonical_roster_role(claims)


async def _enforce_manager_scope_for_entry(
    db: AsyncSession, company_id: uuid.UUID, claims: dict, employee_id: uuid.UUID
) -> None:
    await assert_manager_team_scope(db, company_id, claims, employee_id)


# Literal routes MUST be declared before /{roster_id}


@router.get(
    "/rosters/my",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get current employee's published and approved roster entries",
    dependencies=[Depends(require_roster_self)],
)
async def get_my_rosters(
    month: Optional[int] = Query(None, ge=1, le=12, description="Month (1-12)"),
    year: Optional[int] = Query(None, ge=2000, le=2100, description="Year"),
    claims: Annotated[dict, Depends(require_roster_self)] = None,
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
                ShiftPlanEntry.cancelled_at.is_(None),
                cast(ShiftPlanEntry.approval_status, String) == EntryApprovalStatus.APPROVED.value,
                cast(ShiftPlan.status, String).in_([ShiftPlanStatus.PUBLISHED.value, ShiftPlanStatus.LOCKED.value]),
            )
        )
        .order_by(ShiftPlanEntry.shift_date.asc(), ShiftPlanEntry.split_index.asc())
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
            "split_index": int(getattr(entry, "split_index", 1) or 1),
            "shift_type": entry.shift_type.value,
            "shift_code": getattr(entry, "shift_code", None),
            "shift_name": getattr(entry, "shift_name", None) or shifts_map.get(entry.shift_id, entry.shift_type.value),
            "start_time": entry.start_time.strftime("%H:%M") if entry.start_time else None,
            "end_time": entry.end_time.strftime("%H:%M") if entry.end_time else None,
            "is_overnight": bool(getattr(entry, "is_overnight", False)),
            "is_off": is_off,
            "night_premium_percent": str(entry.night_premium_percent) if getattr(entry, "night_premium_percent", None) is not None else "0.00",
            "work_location": entry.work_location,
            "notes": entry.notes,
        })

    return APIResponse[dict](
        success=True,
        message="Roster entries retrieved." if items else "No published roster entries found for this period.",
        data={
            "month": target_month,
            "year": target_year,
            "timezone": emp_tz.key,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "has_rosters": len(items) > 0,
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
    summary="List roster plans (DRAFT, SUBMITTED, APPROVED, PUBLISHED, LOCKED, REVISED, ARCHIVED)",
    dependencies=[Depends(require_plan_read)],
)
async def list_roster_plans(
    plan_status: Optional[str] = Query(None, alias="status", pattern=r"^(DRAFT|SUBMITTED|APPROVED|PUBLISHED|LOCKED|REVISED|ARCHIVED)$"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    claims: Annotated[dict, Depends(require_plan_read)] = None,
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
    summary="Create a new DRAFT roster plan",
    dependencies=[Depends(require_plan_create)],
)
async def create_roster_plan(
    payload: RosterPlanCreateRequest,
    claims: Annotated[dict, Depends(require_plan_create)] = None,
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
    dependencies=[Depends(require_plan_read)],
)
async def get_roster_plan(
    plan_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_plan_read)] = None,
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
    dependencies=[Depends(require_plan_publish)],
)
async def publish_roster_plan(
    plan_id: uuid.UUID,
    payload: Optional[RosterPlanPublishRequest] = None,
    claims: Annotated[dict, Depends(require_plan_publish)] = None,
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
    dependencies=[Depends(require_plan_archive)],
)
async def archive_roster_plan(
    plan_id: uuid.UUID,
    payload: Optional[RosterPlanArchiveRequest] = None,
    claims: Annotated[dict, Depends(require_plan_archive)] = None,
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
    dependencies=[Depends(require_plan_read)],
)
async def get_roster_plan_revisions(
    plan_id: uuid.UUID,
    limit: int = Query(50, ge=1, le=200),
    claims: Annotated[dict, Depends(require_plan_read)] = None,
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
    dependencies=[Depends(require_plan_read)],
)
async def validate_roster_conflicts(
    payload: RosterConflictCheckRequest,
    claims: Annotated[dict, Depends(require_plan_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    await _enforce_manager_scope_for_entry(db, company_id, claims, payload.employee_id)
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
    dependencies=[Depends(require_plan_read)],
)
async def list_rosters(
    start_date: Optional[date] = Query(None, description="Start date (defaults to first day of current month)"),
    end_date: Optional[date] = Query(None, description="End date (defaults to last day of current month)"),
    date_from: Optional[date] = Query(None, description="Start date alias"),
    date_to: Optional[date] = Query(None, description="End date alias"),
    employee_id: Optional[uuid.UUID] = Query(None),
    department: Optional[str] = Query(None, max_length=100),
    shift_type: Optional[str] = Query(None, max_length=30),
    plan_id: Optional[uuid.UUID] = Query(None),
    approval_status: Optional[str] = Query(None, pattern=r"^(PENDING|APPROVED|REJECTED)$"),
    plan_status: Optional[str] = Query(None, pattern=r"^(DRAFT|SUBMITTED|APPROVED|PUBLISHED|LOCKED|REVISED|ARCHIVED)$"),
    include_drafts: bool = Query(True),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    claims: Annotated[dict, Depends(require_plan_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """List roster entries using company timezone defaults and zero N+1 queries."""
    company_id = _get_company_id(claims)
    allowed_ids: Optional[set[uuid.UUID]] = None
    if not is_org_wide_roster_operator(claims):
        allowed_ids = await get_authorized_manager_employee_ids(db, company_id, _get_user_id(claims))
        if employee_id is not None and employee_id not in (allowed_ids or set()):
            raise AppException(message="Employee is outside your authorized team scope.", status_code=403)
    tz = await get_company_tz(db, str(company_id))
    today = company_today(tz)
    s_date = start_date or date_from or date(today.year, today.month, 1)
    eff_end = end_date or date_to
    if eff_end is None:
        e_date = (
            date(today.year + 1, 1, 1) - timedelta(days=1)
            if today.month == 12
            else date(today.year, today.month + 1, 1) - timedelta(days=1)
        )
    else:
        e_date = eff_end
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
        allowed_employee_ids=allowed_ids,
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
    summary="Create a roster entry with strict validation and conflict detection",
    dependencies=[Depends(require_entry_write)],
)
async def create_roster_entry(
    payload: RosterEntryCreate,
    claims: Annotated[dict, Depends(require_entry_write)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Create a roster entry (defaults to DRAFT/PENDING; returns 409 on conflict/duplicate)."""
    company_id = _get_company_id(claims)
    await _enforce_manager_scope_for_entry(db, company_id, claims, payload.employee_id)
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
    summary="Transactional bulk roster creation",
    dependencies=[Depends(require_entry_bulk)],
)
async def bulk_create_rosters(
    payload: RosterBulkCreateRequest,
    claims: Annotated[dict, Depends(require_entry_bulk)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Bulk create roster entries atomically (or with explicit partial_mode), validating all conflicts."""
    company_id = _get_company_id(claims)
    if not is_org_wide_roster_operator(claims):
        for target_emp_id in payload.employee_ids:
            await _enforce_manager_scope_for_entry(db, company_id, claims, target_emp_id)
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
    summary="Import roster entries from validated CSV file",
    dependencies=[Depends(require_entry_bulk)],
)
async def import_rosters_csv(
    file: UploadFile = File(...),
    plan_id: Optional[uuid.UUID] = Query(None),
    replace_existing: bool = Query(False),
    publish_immediately: bool = Query(False),
    partial_mode: bool = Query(False),
    claims: Annotated[dict, Depends(require_entry_bulk)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    if not is_org_wide_roster_operator(claims):
        raise AppException(message="Only organization administrators may bulk-import roster CSV files.", status_code=403)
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


# ── Dashboard Summary, Policy, Permissions, Weekly Offs, Staffing, Lifecycle, Swaps, Rotations, Templates, Audit, Export ──


@router.get(
    "/rosters/dashboard",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Scoped aggregate roster dashboard metrics independent of pagination (R11)",
    dependencies=[Depends(require_dashboard_read)],
)
async def get_roster_dashboard(
    target_date: Optional[date] = Query(None, alias="date"),
    claims: Annotated[dict, Depends(require_dashboard_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    allowed_ids = None
    if not is_org_wide_roster_operator(claims):
        allowed_ids = await get_authorized_manager_employee_ids(db, company_id, _get_user_id(claims))
    data = await RosterService(db).get_dashboard_summary(
        company_id, target_date=target_date, allowed_employee_ids=allowed_ids
    )
    return APIResponse[dict](success=True, message="Roster dashboard summary retrieved.", data=data, errors=None)


@router.get(
    "/rosters/policy",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get effective organization/branch/department roster policy",
    dependencies=[Depends(require_plan_read)],
)
async def get_roster_policy(
    branch_id: Optional[uuid.UUID] = Query(None),
    department_id: Optional[uuid.UUID] = Query(None),
    claims: Annotated[dict, Depends(require_plan_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    pol = await get_effective_roster_policy(db, company_id, branch_id=branch_id, department_id=department_id)
    return APIResponse[dict](
        success=True,
        message="Effective roster policy retrieved.",
        data={
            "policy_id": str(pol.policy_id) if pol.policy_id else None,
            "company_id": str(pol.company_id),
            "shift_resolution_precedence": list(pol.shift_resolution_precedence),
            "default_weekly_off_days": list(pol.default_weekly_off_days) if pol.default_weekly_off_days is not None else None,
            "weekly_off_mode": pol.weekly_off_mode,
            "allow_split_shifts": pol.allow_split_shifts,
            "min_split_gap_minutes": pol.min_split_gap_minutes,
            "leave_conflict_mode": pol.leave_conflict_mode,
            "post_publish_leave_action": pol.post_publish_leave_action,
            "holiday_work_policy": pol.holiday_work_policy,
            "allow_shift_swaps": pol.allow_shift_swaps,
            "swap_requires_peer_consent": pol.swap_requires_peer_consent,
            "swap_requires_manager_approval": pol.swap_requires_manager_approval,
            "min_rest_hours_between_shifts": str(pol.min_rest_hours_between_shifts) if pol.min_rest_hours_between_shifts is not None else None,
            "max_daily_hours": str(pol.max_daily_hours) if pol.max_daily_hours is not None else None,
            "max_weekly_hours": str(pol.max_weekly_hours) if pol.max_weekly_hours is not None else None,
            "max_consecutive_working_days": pol.max_consecutive_working_days,
            "allow_compliance_exception_override": pol.allow_compliance_exception_override,
            "enforce_min_staffing_on_publish": pol.enforce_min_staffing_on_publish,
            "eligible_employment_types": list(pol.eligible_employment_types) if pol.eligible_employment_types else None,
            "ot_calculation_mode": pol.ot_calculation_mode,
            "require_ot_approval_for_payroll": pol.require_ot_approval_for_payroll,
            "weekend_ot_multiplier": str(pol.weekend_ot_multiplier) if pol.weekend_ot_multiplier is not None else None,
            "holiday_ot_multiplier": str(pol.holiday_ot_multiplier) if pol.holiday_ot_multiplier is not None else None,
            "night_premium_enabled": pol.night_premium_enabled,
            "night_premium_calculation": pol.night_premium_calculation,
            "night_premium_rounding": pol.night_premium_rounding,
        },
        errors=None,
    )


@router.put(
    "/rosters/policy",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Configure tenant/branch/department roster policy (Org Owner only)",
    dependencies=[Depends(require_policy_manage)],
)
async def upsert_roster_policy(
    payload: RosterPolicyUpsertRequest,
    claims: Annotated[dict, Depends(require_policy_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    user_id = _get_user_id(claims)
    conds = [RosterPolicy.company_id == company_id, RosterPolicy.is_active == True]  # noqa: E712
    conds.append(RosterPolicy.branch_id == payload.branch_id if payload.branch_id else RosterPolicy.branch_id.is_(None))
    conds.append(RosterPolicy.department_id == payload.department_id if payload.department_id else RosterPolicy.department_id.is_(None))
    row = (await db.execute(select(RosterPolicy).where(and_(*conds)).with_for_update())).scalars().first()
    if row is None:
        row = RosterPolicy(
            id=uuid.uuid4(),
            company_id=company_id,
            branch_id=payload.branch_id,
            department_id=payload.department_id,
        )
        db.add(row)
    row.policy_name = payload.policy_name
    row.shift_resolution_precedence = payload.shift_resolution_precedence or list(DEFAULT_SHIFT_PRECEDENCE)
    row.default_weekly_off_days = list(payload.default_weekly_off_days)
    row.weekly_off_mode = payload.weekly_off_mode
    row.allow_split_shifts = payload.allow_split_shifts
    row.min_split_gap_minutes = payload.min_split_gap_minutes
    row.leave_conflict_mode = payload.leave_conflict_mode
    row.post_publish_leave_action = payload.post_publish_leave_action
    row.holiday_work_policy = payload.holiday_work_policy
    row.allow_shift_swaps = payload.allow_shift_swaps
    row.swap_requires_peer_consent = payload.swap_requires_peer_consent
    row.swap_requires_manager_approval = payload.swap_requires_manager_approval
    row.min_rest_hours_between_shifts = payload.min_rest_hours_between_shifts
    row.max_daily_hours = payload.max_daily_hours
    row.max_weekly_hours = payload.max_weekly_hours
    row.max_consecutive_working_days = payload.max_consecutive_working_days
    row.allow_compliance_exception_override = payload.allow_compliance_exception_override
    row.enforce_min_staffing_on_publish = payload.enforce_min_staffing_on_publish
    row.eligible_employment_types = payload.eligible_employment_types
    row.ot_calculation_mode = payload.ot_calculation_mode
    row.require_ot_approval_for_payroll = payload.require_ot_approval_for_payroll
    row.weekend_ot_multiplier = payload.weekend_ot_multiplier
    row.holiday_ot_multiplier = payload.holiday_ot_multiplier
    row.night_premium_enabled = payload.night_premium_enabled
    row.night_premium_calculation = payload.night_premium_calculation
    row.night_premium_rounding = payload.night_premium_rounding
    row.version = int(row.version or 1) + 1
    row.updated_by = user_id
    record_roster_audit(
        db,
        company_id=company_id,
        actor_id=user_id,
        entity_type="roster_policy",
        entity_id=str(row.id),
        action="POLICY_UPSERTED",
        new_values={"policy_name": row.policy_name, "version": row.version},
    )
    await db.commit()
    return await get_roster_policy(branch_id=payload.branch_id, department_id=payload.department_id, claims=claims, db=db)


@router.get(
    "/rosters/permissions",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="View role-based roster permissions configuration (Org Owner)",
    dependencies=[Depends(require_permissions_manage)],
)
async def get_roster_permissions(
    claims: Annotated[dict, Depends(require_permissions_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    hr_cfg = (await db.execute(select(Company.hr_settings).where(Company.id == company_id))).scalar_one_or_none() or {}
    return APIResponse[dict](
        success=True,
        message="Roster role permissions retrieved.",
        data={
            "available_permissions": list(ALL_ROSTER_PERMISSIONS),
            "role_overrides": hr_cfg.get("roster_role_permissions") or {},
        },
        errors=None,
    )


@router.put(
    "/rosters/permissions",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Assign tenant roster administrative/managerial permissions (Org Owner only, R17)",
    dependencies=[Depends(require_permissions_manage)],
)
async def update_roster_permissions(
    payload: RosterPermissionsUpdateRequest,
    claims: Annotated[dict, Depends(require_permissions_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    user_id = _get_user_id(claims)
    comp = (await db.execute(select(Company).where(Company.id == company_id).with_for_update())).scalars().first()
    if not comp:
        raise AppException(message="Organization not found.", status_code=404)
    allowed_set = set(ALL_ROSTER_PERMISSIONS)
    cleaned: dict[str, dict[str, list[str]]] = {}
    for role_name, cfg in payload.role_permissions.items():
        rk = str(role_name or "").strip().lower()
        if rk == "super_admin":
            raise AppException(message="Super Admin cannot be granted operational tenant roster permissions.", status_code=403)
        grants = [p for p in (cfg.get("grant") or []) if p in allowed_set]
        revokes = [p for p in (cfg.get("revoke") or []) if p in allowed_set]
        cleaned[rk] = {"grant": grants, "revoke": revokes}
    settings_dict = dict(comp.hr_settings or {})
    settings_dict["roster_role_permissions"] = cleaned
    comp.hr_settings = settings_dict
    record_roster_audit(
        db, company_id=company_id, actor_id=user_id, entity_type="roster_permissions", entity_id=str(company_id),
        action="PERMISSIONS_UPDATED", new_values=cleaned,
    )
    await db.commit()
    return APIResponse[dict](success=True, message="Roster permissions updated.", data={"role_overrides": cleaned}, errors=None)


@router.get(
    "/rosters/weekly-offs",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List employee weekly off schedules (fixed, alternating, rotating)",
    dependencies=[Depends(require_weekly_off_manage)],
)
async def list_weekly_off_schedules(
    employee_id: Optional[uuid.UUID] = Query(None),
    claims: Annotated[dict, Depends(require_weekly_off_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    conds = [EmployeeWeeklyOffSchedule.company_id == company_id, EmployeeWeeklyOffSchedule.is_active == True]  # noqa: E712
    if not is_org_wide_roster_operator(claims):
        allowed_ids = await get_authorized_manager_employee_ids(db, company_id, _get_user_id(claims))
        conds.append(EmployeeWeeklyOffSchedule.employee_id.in_(list(allowed_ids or [])))
    if employee_id is not None:
        conds.append(EmployeeWeeklyOffSchedule.employee_id == employee_id)
    rows = (
        await db.execute(select(EmployeeWeeklyOffSchedule).where(and_(*conds)).order_by(EmployeeWeeklyOffSchedule.effective_from.desc()))
    ).scalars().all()
    items = [
        {
            "id": str(r.id),
            "employee_id": str(r.employee_id),
            "effective_from": r.effective_from.isoformat(),
            "effective_to": r.effective_to.isoformat() if r.effective_to else None,
            "pattern_type": r.pattern_type,
            "weekly_off_days": list(r.weekly_off_days or []),
            "cycle_weeks": r.cycle_weeks,
            "rotation_config": r.rotation_config,
            "reason": r.reason,
        }
        for r in rows
    ]
    return APIResponse[dict](success=True, message="Weekly off schedules retrieved.", data={"items": items, "total": len(items)}, errors=None)


@router.post(
    "/rosters/weekly-offs",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Configure fixed/alternating/rotating employee weekly offs (R23)",
    dependencies=[Depends(require_weekly_off_manage)],
)
async def create_weekly_off_schedule(
    payload: WeeklyOffScheduleCreateRequest,
    claims: Annotated[dict, Depends(require_weekly_off_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    user_id = _get_user_id(claims)
    await _enforce_manager_scope_for_entry(db, company_id, claims, payload.employee_id)
    emp = (
        await db.execute(
            select(Employee).where(Employee.id == payload.employee_id, Employee.company_id == company_id, Employee.is_deleted == False)
        )
    ).scalars().first()
    if not emp:
        raise AppException(message="Employee not found.", status_code=404)

    open_prev = (
        await db.execute(
            select(EmployeeWeeklyOffSchedule)
            .where(
                EmployeeWeeklyOffSchedule.company_id == company_id,
                EmployeeWeeklyOffSchedule.employee_id == payload.employee_id,
                EmployeeWeeklyOffSchedule.effective_to.is_(None),
                EmployeeWeeklyOffSchedule.is_active == True,  # noqa: E712
            )
            .with_for_update()
        )
    ).scalars().first()
    if open_prev:
        if open_prev.effective_from >= payload.effective_from:
            open_prev.is_active = False
            open_prev.effective_to = open_prev.effective_from
        else:
            open_prev.effective_to = payload.effective_from - timedelta(days=1)

    row = EmployeeWeeklyOffSchedule(
        id=uuid.uuid4(),
        company_id=company_id,
        employee_id=payload.employee_id,
        effective_from=payload.effective_from,
        effective_to=payload.effective_to,
        pattern_type=payload.pattern_type,
        weekly_off_days=list(payload.weekly_off_days),
        cycle_weeks=payload.cycle_weeks,
        rotation_config=payload.rotation_config,
        is_active=True,
        reason=payload.reason,
        created_by=user_id,
        updated_by=user_id,
    )
    db.add(row)
    record_roster_audit(
        db, company_id=company_id, actor_id=user_id, employee_id=payload.employee_id,
        entity_type="weekly_off_schedule", entity_id=str(row.id), action="WEEKLY_OFF_CREATED",
        new_values={"pattern_type": row.pattern_type, "weekly_off_days": row.weekly_off_days, "effective_from": row.effective_from.isoformat()},
        reason=payload.reason,
    )
    await db.commit()
    return APIResponse[dict](
        success=True,
        message="Weekly off schedule created.",
        data={"id": str(row.id), "employee_id": str(row.employee_id), "pattern_type": row.pattern_type, "weekly_off_days": row.weekly_off_days},
        errors=None,
    )


@router.delete(
    "/rosters/weekly-offs/{schedule_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Deactivate an employee weekly off schedule",
    dependencies=[Depends(require_weekly_off_manage)],
)
async def delete_weekly_off_schedule(
    schedule_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_weekly_off_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    row = (
        await db.execute(
            select(EmployeeWeeklyOffSchedule).where(EmployeeWeeklyOffSchedule.id == schedule_id, EmployeeWeeklyOffSchedule.company_id == company_id).with_for_update()
        )
    ).scalars().first()
    if not row:
        raise AppException(message="Weekly off schedule not found.", status_code=404)
    await _enforce_manager_scope_for_entry(db, company_id, claims, row.employee_id)
    row.is_active = False
    row.updated_by = _get_user_id(claims)
    await db.commit()
    return APIResponse[dict](success=True, message="Weekly off schedule removed.", data={"deleted": True}, errors=None)


@router.get(
    "/rosters/staffing-rules",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List roster staffing rules (R30)",
    dependencies=[Depends(require_plan_read)],
)
async def list_staffing_rules(
    claims: Annotated[dict, Depends(require_plan_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    rows = (
        await db.execute(select(RosterStaffingRule).where(RosterStaffingRule.company_id == company_id, RosterStaffingRule.is_active == True))  # noqa: E712
    ).scalars().all()
    items = [
        {
            "id": str(r.id),
            "department": r.department,
            "department_id": str(r.department_id) if r.department_id else None,
            "branch_id": str(r.branch_id) if r.branch_id else None,
            "designation": r.designation,
            "shift_id": str(r.shift_id) if r.shift_id else None,
            "day_of_week": r.day_of_week,
            "min_staff": r.min_staff,
            "max_staff": r.max_staff,
            "target_staff": r.target_staff,
            "block_on_breach": r.block_on_breach,
        }
        for r in rows
    ]
    return APIResponse[dict](success=True, message="Staffing rules retrieved.", data={"items": items, "total": len(items)}, errors=None)


@router.post(
    "/rosters/staffing-rules",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Create minimum/maximum roster staffing rule (R30)",
    dependencies=[Depends(require_staffing_manage)],
)
async def create_staffing_rule(
    payload: StaffingRuleCreateRequest,
    claims: Annotated[dict, Depends(require_staffing_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    user_id = _get_user_id(claims)
    rule = RosterStaffingRule(
        id=uuid.uuid4(),
        company_id=company_id,
        department=payload.department,
        department_id=payload.department_id,
        branch_id=payload.branch_id,
        designation=payload.designation,
        shift_id=payload.shift_id,
        day_of_week=payload.day_of_week,
        min_staff=payload.min_staff,
        max_staff=payload.max_staff,
        target_staff=payload.target_staff,
        block_on_breach=payload.block_on_breach,
        created_by=user_id,
    )
    db.add(rule)
    await db.commit()
    return APIResponse[dict](
        success=True,
        message="Staffing rule created.",
        data={"id": str(rule.id), "min_staff": rule.min_staff, "max_staff": rule.max_staff, "block_on_breach": rule.block_on_breach},
        errors=None,
    )


@router.post(
    "/rosters/staffing/evaluate",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Evaluate staffing coverage against active rules for a period or plan (R30)",
    dependencies=[Depends(require_plan_read)],
)
async def evaluate_staffing(
    payload: StaffingEvaluateRequest,
    claims: Annotated[dict, Depends(require_plan_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    report = await RosterComplianceEngine(db).evaluate_staffing_requirements(
        company_id, start_date=payload.start_date, end_date=payload.end_date, plan_id=payload.plan_id
    )
    return APIResponse[dict](success=True, message="Staffing evaluation completed.", data=report, errors=None)


@router.post(
    "/rosters/plans/{plan_id}/submit",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Submit a DRAFT roster plan for approval (R32)",
    dependencies=[Depends(require_plan_submit)],
)
async def submit_roster_plan(
    plan_id: uuid.UUID,
    payload: Optional[RosterPlanLifecycleRequest] = None,
    claims: Annotated[dict, Depends(require_plan_submit)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    req = payload or RosterPlanLifecycleRequest()
    data = await RosterService(db).submit_plan(
        plan_id, _get_company_id(claims), _get_user_id(claims), expected_version=req.expected_version, reason=req.reason
    )
    return APIResponse[dict](success=True, message="Roster plan submitted.", data=data, errors=None)


@router.post(
    "/rosters/plans/{plan_id}/approve",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Approve a roster plan before publication (R32)",
    dependencies=[Depends(require_plan_approve)],
)
async def approve_roster_plan(
    plan_id: uuid.UUID,
    payload: Optional[RosterPlanLifecycleRequest] = None,
    claims: Annotated[dict, Depends(require_plan_approve)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    req = payload or RosterPlanLifecycleRequest()
    data = await RosterService(db).approve_plan(
        plan_id, _get_company_id(claims), _get_user_id(claims), expected_version=req.expected_version, reason=req.reason
    )
    return APIResponse[dict](success=True, message="Roster plan approved.", data=data, errors=None)


@router.post(
    "/rosters/plans/{plan_id}/reject",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Reject a submitted roster plan back to DRAFT (R32)",
    dependencies=[Depends(require_plan_approve)],
)
async def reject_roster_plan(
    plan_id: uuid.UUID,
    payload: RosterPlanLifecycleReasonRequiredRequest,
    claims: Annotated[dict, Depends(require_plan_approve)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    data = await RosterService(db).reject_plan(
        plan_id, _get_company_id(claims), _get_user_id(claims), expected_version=payload.expected_version, reason=payload.reason
    )
    return APIResponse[dict](success=True, message="Roster plan rejected to DRAFT.", data=data, errors=None)


@router.post(
    "/rosters/plans/{plan_id}/lock",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Lock a published roster plan against modifications (R20/R32)",
    dependencies=[Depends(require_plan_lock)],
)
async def lock_roster_plan(
    plan_id: uuid.UUID,
    payload: Optional[RosterPlanLifecycleRequest] = None,
    claims: Annotated[dict, Depends(require_plan_lock)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    req = payload or RosterPlanLifecycleRequest()
    data = await RosterService(db).lock_plan(
        plan_id, _get_company_id(claims), _get_user_id(claims), expected_version=req.expected_version, reason=req.reason
    )
    return APIResponse[dict](success=True, message="Roster plan locked.", data=data, errors=None)


@router.post(
    "/rosters/plans/{plan_id}/unlock",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Unlock a locked roster plan with mandatory audit reason (R20/R32)",
    dependencies=[Depends(require_plan_unlock)],
)
async def unlock_roster_plan(
    plan_id: uuid.UUID,
    payload: RosterPlanLifecycleReasonRequiredRequest,
    claims: Annotated[dict, Depends(require_plan_unlock)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    data = await RosterService(db).unlock_plan(
        plan_id, _get_company_id(claims), _get_user_id(claims), expected_version=payload.expected_version, reason=payload.reason
    )
    return APIResponse[dict](success=True, message="Roster plan unlocked.", data=data, errors=None)


@router.post(
    "/rosters/plans/{plan_id}/revise",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Create a controlled revision from a published roster plan (R20/R32/R33)",
    dependencies=[Depends(require_plan_revise)],
)
async def revise_roster_plan(
    plan_id: uuid.UUID,
    payload: RosterPlanLifecycleReasonRequiredRequest,
    claims: Annotated[dict, Depends(require_plan_revise)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    data = await RosterService(db).revise_plan(
        plan_id, _get_company_id(claims), _get_user_id(claims), expected_version=payload.expected_version, reason=payload.reason
    )
    return APIResponse[dict](success=True, message="Roster plan transitioned to REVISED.", data=data, errors=None)


@router.get(
    "/rosters/swaps",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List shift swap requests (scoped by role: Admin all, Manager team, Employee own/target)",
    dependencies=[Depends(require_swap_self)],
)
async def list_shift_swaps(
    status_filter: Optional[str] = Query(None, alias="status"),
    claims: Annotated[dict, Depends(require_swap_self)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    user_id = _get_user_id(claims)
    conds = [ShiftSwapRequest.company_id == company_id]
    if status_filter:
        conds.append(ShiftSwapRequest.status == status_filter.strip().upper())
    if not is_org_wide_roster_operator(claims):
        if canonical_roster_role(claims) == "manager":
            allowed_ids = list((await get_authorized_manager_employee_ids(db, company_id, user_id)) or [])
            conds.append(
                or_(
                    ShiftSwapRequest.requester_employee_id.in_(allowed_ids),
                    ShiftSwapRequest.target_employee_id.in_(allowed_ids),
                )
            )
        else:
            emp_id = (
                await db.execute(select(Employee.id).where(Employee.company_id == company_id, Employee.user_id == user_id, Employee.is_deleted == False))
            ).scalar_one_or_none()
            if not emp_id:
                return APIResponse[dict](success=True, message="Swaps retrieved.", data={"items": [], "total": 0}, errors=None)
            conds.append(or_(ShiftSwapRequest.requester_employee_id == emp_id, ShiftSwapRequest.target_employee_id == emp_id))
    rows = (
        await db.execute(select(ShiftSwapRequest).where(and_(*conds)).order_by(ShiftSwapRequest.created_at.desc()))
    ).scalars().all()
    items = [
        {
            "id": str(r.id),
            "requester_employee_id": str(r.requester_employee_id),
            "target_employee_id": str(r.target_employee_id),
            "requester_shift_date": r.requester_shift_date.isoformat(),
            "target_shift_date": r.target_shift_date.isoformat(),
            "peer_consent_status": r.peer_consent_status,
            "status": r.status,
            "reason": r.reason,
            "review_note": r.review_note,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
    return APIResponse[dict](success=True, message="Shift swaps retrieved.", data={"items": items, "total": len(items)}, errors=None)


@router.post(
    "/rosters/swaps",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Submit an atomic shift swap request (R25)",
    dependencies=[Depends(require_swap_self)],
)
async def create_shift_swap(
    payload: ShiftSwapCreateRequest,
    claims: Annotated[dict, Depends(require_swap_self)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    swap = await ShiftSwapService(db).create_swap_request(
        company_id=_get_company_id(claims),
        requester_user_id=_get_user_id(claims),
        requester_entry_id=payload.requester_entry_id,
        target_employee_id=payload.target_employee_id,
        target_entry_id=payload.target_entry_id,
        reason=payload.reason,
        idempotency_key=payload.idempotency_key,
    )
    return APIResponse[dict](
        success=True,
        message="Shift swap request submitted.",
        data={"id": str(swap.id), "status": swap.status, "peer_consent_status": swap.peer_consent_status},
        errors=None,
    )


@router.post(
    "/rosters/swaps/{swap_id}/consent",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Peer consent accept/decline on a shift swap request (R25)",
    dependencies=[Depends(require_swap_self)],
)
async def respond_swap_consent(
    swap_id: uuid.UUID,
    payload: ShiftSwapPeerConsentRequest,
    claims: Annotated[dict, Depends(require_swap_self)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    swap = await ShiftSwapService(db).respond_peer_consent(
        swap_id=swap_id,
        company_id=_get_company_id(claims),
        target_user_id=_get_user_id(claims),
        accept=payload.accept,
        note=payload.note,
    )
    return APIResponse[dict](
        success=True,
        message="Peer consent recorded.",
        data={"id": str(swap.id), "status": swap.status, "peer_consent_status": swap.peer_consent_status},
        errors=None,
    )


@router.post(
    "/rosters/swaps/{swap_id}/approve",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Approve and atomically apply a shift swap after compliance checks (R25)",
    dependencies=[Depends(require_swap_approve)],
)
async def approve_shift_swap(
    swap_id: uuid.UUID,
    payload: Optional[ShiftSwapDecisionRequest] = None,
    claims: Annotated[dict, Depends(require_swap_approve)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    swap = await ShiftSwapService(db).approve_swap_request(
        swap_id=swap_id,
        company_id=_get_company_id(claims),
        reviewer_user_id=_get_user_id(claims),
        reviewer_claims=claims,
        note=payload.note if payload else None,
    )
    return APIResponse[dict](success=True, message="Shift swap approved and applied.", data={"id": str(swap.id), "status": swap.status}, errors=None)


@router.post(
    "/rosters/swaps/{swap_id}/reject",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Reject a shift swap request (R25)",
    dependencies=[Depends(require_swap_approve)],
)
async def reject_shift_swap(
    swap_id: uuid.UUID,
    payload: ShiftSwapRejectRequest,
    claims: Annotated[dict, Depends(require_swap_approve)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    swap = await ShiftSwapService(db).reject_swap_request(
        swap_id=swap_id,
        company_id=_get_company_id(claims),
        reviewer_user_id=_get_user_id(claims),
        reviewer_claims=claims,
        reason=payload.reason,
    )
    return APIResponse[dict](success=True, message="Shift swap rejected.", data={"id": str(swap.id), "status": swap.status}, errors=None)


@router.post(
    "/rosters/swaps/{swap_id}/withdraw",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Withdraw or cancel a pending shift swap request (R25)",
    dependencies=[Depends(require_swap_self)],
)
async def withdraw_shift_swap(
    swap_id: uuid.UUID,
    payload: Optional[ShiftSwapDecisionRequest] = None,
    claims: Annotated[dict, Depends(require_swap_self)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    swap = await ShiftSwapService(db).withdraw_or_cancel_swap(
        swap_id=swap_id,
        company_id=_get_company_id(claims),
        actor_user_id=_get_user_id(claims),
        actor_claims=claims,
        reason=payload.note if payload else None,
    )
    return APIResponse[dict](success=True, message="Shift swap updated.", data={"id": str(swap.id), "status": swap.status}, errors=None)


@router.get(
    "/rosters/rotations",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List shift rotation patterns (R34)",
    dependencies=[Depends(require_plan_read)],
)
async def list_rotation_patterns(
    claims: Annotated[dict, Depends(require_plan_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    rows = (
        await db.execute(select(ShiftRotationPattern).where(ShiftRotationPattern.company_id == company_id, ShiftRotationPattern.is_active == True))  # noqa: E712
    ).scalars().all()
    items = [
        {"id": str(r.id), "name": r.name, "code": r.code, "rotation_type": r.rotation_type, "cycle_length_days": r.cycle_length_days, "sequence": r.sequence_json}
        for r in rows
    ]
    return APIResponse[dict](success=True, message="Rotation patterns retrieved.", data={"items": items, "total": len(items)}, errors=None)


@router.post(
    "/rosters/rotations",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Create automatic shift rotation pattern (R34)",
    dependencies=[Depends(require_rotation_manage)],
)
async def create_rotation_pattern(
    payload: ShiftRotationPatternCreateRequest,
    claims: Annotated[dict, Depends(require_rotation_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    pat = await ShiftRotationService(db).create_pattern(
        company_id=_get_company_id(claims),
        created_by=_get_user_id(claims),
        name=payload.name,
        code=payload.code,
        rotation_type=payload.rotation_type,
        cycle_length_days=payload.cycle_length_days,
        sequence=payload.sequence,
    )
    return APIResponse[dict](success=True, message="Rotation pattern created.", data={"id": str(pat.id), "code": pat.code}, errors=None)


@router.post(
    "/rosters/rotations/{pattern_id}/assign",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Assign employees to a shift rotation cycle (R34)",
    dependencies=[Depends(require_rotation_manage)],
)
async def assign_rotation_pattern(
    pattern_id: uuid.UUID,
    payload: ShiftRotationAssignRequest,
    claims: Annotated[dict, Depends(require_rotation_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    created = await ShiftRotationService(db).assign_pattern(
        company_id=_get_company_id(claims),
        pattern_id=pattern_id,
        employee_ids=payload.employee_ids,
        start_date=payload.start_date,
        end_date=payload.end_date,
        offset_days=payload.offset_days,
        actor_id=_get_user_id(claims),
    )
    return APIResponse[dict](success=True, message=f"Assigned rotation to {len(created)} employee(s).", data={"assigned_count": len(created)}, errors=None)


@router.post(
    "/rosters/rotations/generate",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Generate roster entries from active shift rotations (R34)",
    dependencies=[Depends(require_rotation_manage)],
)
async def generate_rotation_rosters(
    payload: ShiftRotationGenerateRequest,
    claims: Annotated[dict, Depends(require_rotation_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    res = await ShiftRotationService(db).generate_for_period(
        company_id=_get_company_id(claims),
        actor_id=_get_user_id(claims),
        start_date=payload.start_date,
        end_date=payload.end_date,
        plan_id=payload.plan_id,
        employee_ids=payload.employee_ids,
    )
    return APIResponse[dict](success=True, message="Rotation rosters generated.", data=res, errors=None)


@router.get(
    "/rosters/templates",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List recurring roster templates (R35)",
    dependencies=[Depends(require_plan_read)],
)
async def list_roster_templates(
    claims: Annotated[dict, Depends(require_plan_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    rows = (
        await db.execute(select(RosterTemplate).where(RosterTemplate.company_id == company_id, RosterTemplate.is_active == True))  # noqa: E712
    ).scalars().all()
    items = [
        {"id": str(t.id), "name": t.name, "code": t.code, "recurrence_type": t.recurrence_type, "version": t.version, "effective_from": t.effective_from.isoformat()}
        for t in rows
    ]
    return APIResponse[dict](success=True, message="Roster templates retrieved.", data={"items": items, "total": len(items)}, errors=None)


@router.post(
    "/rosters/templates",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Create recurring roster template & version v1 (R35)",
    dependencies=[Depends(require_template_manage)],
)
async def create_roster_template(
    payload: RosterTemplateCreateRequest,
    claims: Annotated[dict, Depends(require_template_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    tpl, ver = await RosterTemplateService(db).create_template(
        company_id=_get_company_id(claims),
        created_by=_get_user_id(claims),
        name=payload.name,
        code=payload.code,
        recurrence_type=payload.recurrence_type,
        effective_from=payload.effective_from,
        effective_to=payload.effective_to,
        pattern=payload.pattern,
        department=payload.department,
        branch_id=payload.branch_id,
        exceptions=payload.exceptions,
        respect_holidays=payload.respect_holidays,
        respect_weekly_offs=payload.respect_weekly_offs,
    )
    return APIResponse[dict](success=True, message="Roster template created.", data={"id": str(tpl.id), "code": tpl.code, "version": ver.version_number}, errors=None)


@router.post(
    "/rosters/templates/{template_id}/generate",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Generate roster plan entries from recurring template (R35)",
    dependencies=[Depends(require_template_manage)],
)
async def generate_from_roster_template(
    template_id: uuid.UUID,
    payload: RosterTemplateGenerateRequest,
    claims: Annotated[dict, Depends(require_template_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    res = await RosterTemplateService(db).generate_from_template(
        company_id=_get_company_id(claims),
        template_id=template_id,
        start_date=payload.start_date,
        end_date=payload.end_date,
        employee_ids=payload.employee_ids,
        actor_id=_get_user_id(claims),
        plan_id=payload.plan_id,
    )
    return APIResponse[dict](success=True, message="Roster template applied.", data=res, errors=None)


@router.get(
    "/rosters/audit-logs",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Query immutable roster audit logs (R38)",
    dependencies=[Depends(require_audit_read)],
)
async def list_roster_audit_logs(
    employee_id: Optional[uuid.UUID] = Query(None),
    entity_type: Optional[str] = Query(None, max_length=60),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    claims: Annotated[dict, Depends(require_audit_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    conds = [RosterAuditLog.company_id == company_id]
    if employee_id:
        conds.append(RosterAuditLog.employee_id == employee_id)
    if entity_type:
        conds.append(RosterAuditLog.entity_type == entity_type.strip())
    total = (await db.execute(select(func.count(RosterAuditLog.id)).where(and_(*conds)))).scalar() or 0
    rows = (
        await db.execute(
            select(RosterAuditLog).where(and_(*conds)).order_by(RosterAuditLog.created_at.desc()).offset((page - 1) * limit).limit(limit)
        )
    ).scalars().all()
    items = [
        {
            "id": str(r.id),
            "entity_type": r.entity_type,
            "entity_id": r.entity_id,
            "employee_id": str(r.employee_id) if r.employee_id else None,
            "actor_id": str(r.actor_id) if r.actor_id else None,
            "action": r.action,
            "reason": r.reason,
            "exception_type": r.exception_type,
            "correlation_id": r.correlation_id,
            "previous_values": r.previous_values,
            "new_values": r.new_values,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
    return APIResponse[dict](success=True, message="Audit logs retrieved.", data={"items": items, "total": int(total), "page": page, "limit": limit}, errors=None)


@router.get(
    "/rosters/export",
    status_code=status.HTTP_200_OK,
    summary="Export tenant/team roster schedule as CSV (R16, R17)",
    dependencies=[Depends(require_export)],
)
async def export_rosters_csv(
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    claims: Annotated[dict, Depends(require_export)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
):
    import csv
    import io

    company_id = _get_company_id(claims)
    allowed_ids = None
    if not is_org_wide_roster_operator(claims):
        allowed_ids = await get_authorized_manager_employee_ids(db, company_id, _get_user_id(claims))
    tz = await get_company_tz(db, str(company_id))
    today = company_today(tz)
    s_date = start_date or date(today.year, today.month, 1)
    e_date = end_date or (date(today.year + 1, 1, 1) - timedelta(days=1) if today.month == 12 else date(today.year, today.month + 1, 1) - timedelta(days=1))
    items, _ = await RosterService(db).list_entries(
        company_id=company_id,
        date_from=s_date,
        date_to=e_date,
        include_drafts=True,
        page=1,
        limit=2000,
        allowed_employee_ids=allowed_ids,
    )
    def _csv_safe(val: Any) -> str:
        s = "" if val is None else str(val)
        return f"'{s}" if s.startswith(("=", "+", "-", "@", "\t", "\r")) else s

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["employee_code", "employee_name", "department", "shift_date", "shift", "shift_type", "start_time", "end_time", "status", "plan_status"])
    for it in items:
        writer.writerow([
            _csv_safe(it.get("employee_code", "")),
            _csv_safe(it.get("employee_name", "")),
            _csv_safe(it.get("department", "")),
            _csv_safe(it.get("shift_date", "")),
            _csv_safe(it.get("shift", "")),
            _csv_safe(it.get("shift_type", "")),
            _csv_safe(it.get("start_time", "") or ""),
            _csv_safe(it.get("end_time", "") or ""),
            _csv_safe(it.get("approval_status", "")),
            _csv_safe(it.get("plan_status", "") or ""),
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=rosters_{s_date}_{e_date}.csv"},
    )


@router.get(
    "/rosters/{roster_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get roster entry by ID (Admin and Managers)",
    dependencies=[Depends(require_plan_read)],
)
async def get_roster_entry(
    roster_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_plan_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    data = await RosterService(db).get_entry_detail(roster_id, company_id)
    await _enforce_manager_scope_for_entry(db, company_id, claims, uuid.UUID(data["employee_id"]))
    return APIResponse[dict](success=True, message="Roster entry retrieved.", data=data, errors=None)


@router.put(
    "/rosters/{roster_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Update roster entry with optimistic locking and conflict checks (Admin and Managers)",
    dependencies=[Depends(require_entry_write)],
)
async def update_roster_entry(
    roster_id: uuid.UUID,
    payload: RosterEntryUpdate,
    claims: Annotated[dict, Depends(require_entry_write)] = None,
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
    dependencies=[Depends(require_entry_write)],
)
async def patch_roster_entry(
    roster_id: uuid.UUID,
    payload: RosterEntryUpdate,
    claims: Annotated[dict, Depends(require_entry_write)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    return await update_roster_entry(roster_id, payload, claims, db)


@router.post(
    "/rosters/{roster_id}/approve",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Approve a pending/rejected roster entry (Admin or reporting Manager)",
    dependencies=[Depends(require_entry_approve)],
)
async def approve_roster_entry(
    roster_id: uuid.UUID,
    payload: Optional[RosterEntryDecisionRequest] = None,
    claims: Annotated[dict, Depends(require_entry_approve)] = None,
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
    dependencies=[Depends(require_entry_approve)],
)
async def reject_roster_entry(
    roster_id: uuid.UUID,
    payload: RosterEntryDecisionRequest,
    claims: Annotated[dict, Depends(require_entry_approve)] = None,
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
    dependencies=[Depends(require_plan_read)],
)
async def get_roster_entry_revisions(
    roster_id: uuid.UUID,
    limit: int = Query(50, ge=1, le=200),
    claims: Annotated[dict, Depends(require_plan_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    svc = RosterService(db)
    existing = await svc.get_entry_detail(roster_id, company_id)
    await _enforce_manager_scope_for_entry(db, company_id, claims, uuid.UUID(existing["employee_id"]))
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
    dependencies=[Depends(require_entry_write)],
)
async def delete_roster_entry(
    roster_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_entry_write)] = None,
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
