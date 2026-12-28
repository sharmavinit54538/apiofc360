"""Shift Management API Routes."""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.schemas.shift import (
    ShiftAssignRequest,
    ShiftChangeRejectRequest,
    ShiftChangeRequestAction,
    ShiftCreate,
    ShiftDeactivateRequest,
    ShiftReassignRequest,
    ShiftUpdate,
)
from app.attendance.services.roster_rbac import (
    ROSTER_CHANGE_APPROVE,
    ROSTER_CHANGE_SELF,
    ROSTER_SCHEDULE_SELF,
    ROSTER_SHIFT_DELETE,
    ROSTER_SHIFT_MANAGE,
    ROSTER_SHIFT_READ,
    assert_manager_team_scope,
    canonical_roster_role,
    extract_verified_tenant_context,
    get_authorized_manager_employee_ids,
    is_org_wide_roster_operator,
    require_roster_permission,
)
from app.attendance.services.shift_management_service import ShiftManagementService
from app.attendance.services.shift_service import ShiftService
from app.attendance.utils.timezone import company_today, get_company_tz, get_employee_tz
from app.core.exceptions import AppException
from app.db.database import get_db_session
from app.models.employee import Employee
from app.models.shift import Shift, ShiftVersion
from app.schemas.auth import APIResponse

router = APIRouter()

_ADMIN_ROLES = {"org_owner", "organization_owner", "owner", "admin", "company_admin", "hr_admin", "it_admin"}

require_shift_read = require_roster_permission(ROSTER_SHIFT_READ)
require_shift_manage = require_roster_permission(ROSTER_SHIFT_MANAGE)
require_shift_delete = require_roster_permission(ROSTER_SHIFT_DELETE)
require_change_approve = require_roster_permission(ROSTER_CHANGE_APPROVE)
require_change_self = require_roster_permission(ROSTER_CHANGE_SELF)
require_schedule_read = require_roster_permission(ROSTER_SCHEDULE_SELF, ROSTER_SHIFT_READ)


def _get_company_id(claims: dict) -> uuid.UUID:
    _, company_id, _ = extract_verified_tenant_context(claims)
    return company_id


def _get_user_id(claims: dict) -> uuid.UUID:
    user_id, _, _ = extract_verified_tenant_context(claims)
    return user_id


def _get_role(claims: dict) -> str:
    return canonical_roster_role(claims)


def _to_time(val: Any) -> Optional[time]:
    if val is None:
        return None
    if isinstance(val, time):
        return val
    if isinstance(val, datetime):
        return val.time()
    if isinstance(val, str):
        val_str = val.strip()
        if not val_str:
            return None
        for fmt in ("%H:%M:%S", "%H:%M", "%I:%M %p", "%I:%M%p"):
            try:
                return datetime.strptime(val_str, fmt).time()
            except ValueError:
                continue
        try:
            return time.fromisoformat(val_str)
        except (ValueError, TypeError):
            return None
    return None


def _format_time(time_obj: Any) -> str:
    if time_obj is None:
        return ""
    if isinstance(time_obj, time):
        return time_obj.strftime("%H:%M")
    parsed = _to_time(time_obj)
    if parsed is not None:
        return parsed.strftime("%H:%M")
    if isinstance(time_obj, str):
        val_str = time_obj.strip()
        return val_str[:5] if len(val_str) >= 5 else val_str
    return ""


def _calculate_duration_hours(start_time: Any, end_time: Any) -> float:
    st = _to_time(start_time)
    et = _to_time(end_time)
    if st is None or et is None:
        return 0.0
    start_minutes = st.hour * 60 + st.minute
    end_minutes = et.hour * 60 + et.minute
    if end_minutes <= start_minutes:
        end_minutes += 24 * 60
    return round((end_minutes - start_minutes) / 60.0, 2)


def _serialize_shift(shift: Shift, emp_count: int = 0) -> dict[str, Any]:
    """Serialize a Shift row with full schedule, break, grace, version, Decimal premium, and status attributes."""
    duration_hours = _calculate_duration_hours(shift.start_time, shift.end_time)
    work_hours = float(shift.work_hours) if getattr(shift, "work_hours", None) is not None else duration_hours
    working_days = list(shift.working_days) if getattr(shift, "working_days", None) else ["Mon", "Tue", "Wed", "Thu", "Fri"]
    prem_dec = Decimal(str(getattr(shift, "night_premium_percent", 0) or "0.00")).quantize(Decimal("0.01"))
    return {
        "id": str(shift.id),
        "code": getattr(shift, "code", None),
        "shift_code": getattr(shift, "code", None),
        "name": shift.name,
        "start_time": _format_time(shift.start_time),
        "end_time": _format_time(shift.end_time),
        "is_overnight": bool(shift.is_overnight),
        "is_night_shift": bool(getattr(shift, "is_night_shift", False)),
        "night_premium_percent": prem_dec,
        "night_premium_percent_str": str(prem_dec),
        "night_premium_fixed_paise": getattr(shift, "night_premium_fixed_paise", None),
        "split_shift_allowed": bool(getattr(shift, "split_shift_allowed", False)),
        "department": getattr(shift, "department", None),
        "department_id": str(shift.department_id) if getattr(shift, "department_id", None) else None,
        "branch_id": str(shift.branch_id) if getattr(shift, "branch_id", None) else None,
        "duration_minutes": int(getattr(shift, "duration_minutes", 0) or round(duration_hours * 60)),
        "duration_hours": duration_hours,
        "work_hours": work_hours,
        "break_duration_minutes": int(getattr(shift, "break_duration_minutes", 60) or 0),
        "grace_period_minutes": int(getattr(shift, "grace_period_minutes", 15) or 0),
        "working_days": working_days,
        "is_active": bool(getattr(shift, "is_active", True)),
        "is_default": bool(getattr(shift, "is_default", False)),
        "version": int(getattr(shift, "version", 1) or 1),
        "status": "ACTIVE" if getattr(shift, "is_active", True) else "INACTIVE",
        "color": getattr(shift, "color", None),
        "description": getattr(shift, "description", None),
        "employee_count": emp_count,
        "assigned_employees_count": emp_count,
        "created_at": shift.created_at.isoformat() if shift.created_at else None,
        "updated_at": shift.updated_at.isoformat() if getattr(shift, "updated_at", None) else None,
    }


def _serialize_shift_version(ver: ShiftVersion) -> dict[str, Any]:
    prem_dec = Decimal(str(ver.night_premium_percent or "0.00")).quantize(Decimal("0.01"))
    return {
        "id": str(ver.id),
        "shift_id": str(ver.shift_id),
        "version_number": ver.version_number,
        "effective_from": ver.effective_from.isoformat(),
        "effective_to": ver.effective_to.isoformat() if ver.effective_to else None,
        "code": ver.code,
        "name": ver.name,
        "start_time": _format_time(ver.start_time),
        "end_time": _format_time(ver.end_time),
        "is_overnight": bool(ver.is_overnight),
        "duration_minutes": ver.duration_minutes,
        "break_duration_minutes": ver.break_duration_minutes,
        "grace_period_minutes": ver.grace_period_minutes,
        "work_hours": float(ver.work_hours),
        "is_night_shift": bool(ver.is_night_shift),
        "night_premium_percent": prem_dec,
        "night_premium_percent_str": str(prem_dec),
        "night_premium_fixed_paise": getattr(ver, "night_premium_fixed_paise", None),
        "split_shift_allowed": bool(getattr(ver, "split_shift_allowed", False)),
        "working_days": list(ver.working_days or ["Mon", "Tue", "Wed", "Thu", "Fri"]),
        "is_active": bool(ver.is_active),
        "created_by": str(ver.created_by) if ver.created_by else None,
        "change_reason": ver.change_reason,
        "created_at": ver.created_at.isoformat() if ver.created_at else None,
    }


def _serialize_change_request_model(
    r: Any,
    shifts_map: Optional[dict[uuid.UUID, str]] = None,
) -> dict[str, Any]:
    s_map = shifts_map or {}
    return {
        "id": str(r.id),
        "employee_id": str(r.employee_id),
        "current_shift_id": str(r.current_shift_id) if r.current_shift_id else None,
        "current_shift_name": s_map.get(r.current_shift_id) if r.current_shift_id else None,
        "requested_shift_id": str(r.requested_shift_id),
        "requested_shift_name": s_map.get(r.requested_shift_id),
        "effective_date": r.effective_date.isoformat(),
        "end_date": r.end_date.isoformat() if getattr(r, "end_date", None) else None,
        "reason": r.reason,
        "status": r.status,
        "reviewed_by": str(r.reviewed_by) if r.reviewed_by else None,
        "reviewed_at": r.reviewed_at.isoformat() if r.reviewed_at else None,
        "review_note": r.review_note,
    }


async def _load_shift_names_for_request(
    db: AsyncSession, company_id: uuid.UUID, r: Any
) -> dict[uuid.UUID, str]:
    ids = {r.requested_shift_id}
    if r.current_shift_id:
        ids.add(r.current_shift_id)
    rows = (
        await db.execute(select(Shift.id, Shift.name).where(Shift.company_id == company_id, Shift.id.in_(ids)))
    ).all()
    return {row[0]: row[1] for row in rows}


# Static & literal routes MUST come before /{shift_id} to avoid path capture


@router.get(
    "/shifts/active-options",
    response_model=APIResponse[dict],
    summary="Active shift choices for authenticated employees",
)
async def get_employee_shift_options(
    claims: Annotated[dict, Depends(require_shift_read)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    shifts = await ShiftManagementService(db).get_active_shifts_options(company_id)
    return APIResponse(
        success=True,
        message="Active shifts retrieved.",
        data={
            "options": [
                {
                    "id": str(s.id),
                    "name": s.name,
                    "start_time": _format_time(s.start_time),
                    "end_time": _format_time(s.end_time),
                    "is_overnight": bool(s.is_overnight),
                }
                for s in shifts
            ]
        },
        errors=None,
    )


@router.get(
    "/shifts/options",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get active shifts for dropdown (Admin and Managers)",
    dependencies=[Depends(require_shift_read)],
)
async def get_shifts_options(
    claims: Annotated[dict, Depends(require_shift_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    shifts = await ShiftManagementService(db).get_active_shifts_options(company_id)
    options = [
        {
            "id": str(s.id),
            "value": s.name,
            "label": f"{s.name} ({_format_time(s.start_time)} - {_format_time(s.end_time)})",
            "name": s.name,
            "start_time": _format_time(s.start_time),
            "end_time": _format_time(s.end_time),
        }
        for s in shifts
    ]
    return APIResponse[dict](
        success=True,
        message="Active shifts retrieved.",
        data={"options": options},
        errors=None,
    )


@router.get(
    "/shifts",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List shifts with pagination and filters (Admin and Managers)",
    dependencies=[Depends(require_shift_read)],
)
async def list_shifts(
    search: Optional[str] = Query(None, max_length=100),
    is_active: Optional[bool] = Query(None),
    night_shift: Optional[bool] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    claims: Annotated[dict, Depends(require_shift_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """List shifts with pagination and batch employee counts (zero N+1)."""
    company_id = _get_company_id(claims)
    shifts, total = await ShiftManagementService(db).list_shifts(
        company_id,
        search=search,
        is_active=is_active,
        night_shift=night_shift,
        page=page,
        limit=limit,
    )
    items = [
        _serialize_shift(s, emp_count=int(getattr(s, "_assigned_employees_count", 0) or 0))
        for s in shifts
    ]
    return APIResponse[dict](
        success=True,
        message="Shifts retrieved.",
        data={"page": page, "limit": limit, "total": total, "items": items},
        errors=None,
    )


@router.post(
    "/shifts",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Create a new shift (Admin)",
    dependencies=[Depends(require_shift_manage)],
)
async def create_shift(
    payload: ShiftCreate,
    claims: Annotated[dict, Depends(require_shift_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Create a validated shift configuration with initial effective-dated version v1."""
    company_id = _get_company_id(claims)
    user_id = _get_user_id(claims)
    from sqlalchemy import func as sa_func, select as sa_select
    from app.models.shift import Shift
    from app.services.entitlement_service import assert_resource_limit

    shift_count = (
        await db.execute(
            sa_select(sa_func.count(Shift.id)).where(
                Shift.company_id == company_id,
                Shift.deleted_at.is_(None),
                Shift.is_active.is_(True),
            )
        )
    ).scalar() or 0
    await assert_resource_limit(db, company_id, "max_shifts", int(shift_count), 1, resource_label="shift")
    shift = await ShiftManagementService(db).create_shift(
        company_id=company_id,
        created_by=user_id,
        name=payload.name,
        code=payload.code,
        start_time=payload.start_time,
        end_time=payload.end_time,
        grace_period_minutes=payload.grace_period_minutes,
        break_duration_minutes=payload.break_duration_minutes,
        is_night_shift=payload.is_night_shift,
        night_premium_percent=payload.night_premium_percent,
        working_days=payload.working_days,
        is_active=payload.is_active,
        is_default=payload.is_default,
        color=payload.color,
        description=payload.description,
        department=payload.department,
        department_id=payload.department_id,
        branch_id=payload.branch_id,
        split_shift_allowed=payload.split_shift_allowed,
        night_premium_fixed_paise=payload.night_premium_fixed_paise,
    )
    return APIResponse[dict](
        success=True,
        message="Shift created.",
        data=_serialize_shift(shift, emp_count=0),
        errors=None,
    )


@router.get(
    "/shifts/change-requests",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List shift change requests (Admin all; Manager direct reports)",
    dependencies=[Depends(require_change_approve)],
)
async def list_shift_change_requests(
    status_filter: Optional[str] = Query(None, alias="status", pattern=r"^(PENDING|APPROVED|REJECTED|CANCELLED)$"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    claims: Annotated[dict, Depends(require_change_approve)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    manager_user_id = None if is_org_wide_roster_operator(claims) else _get_user_id(claims)
    items, total = await ShiftManagementService(db).list_change_requests(
        company_id,
        status=status_filter,
        page=page,
        limit=limit,
        manager_user_id=manager_user_id,
    )
    return APIResponse[dict](
        success=True,
        message="Shift change requests retrieved.",
        data={"items": items, "total": total, "page": page, "limit": limit},
        errors=None,
    )


@router.post(
    "/shifts/change-requests/{request_id}/approve",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Approve a shift change request (Admin or reporting Manager)",
    dependencies=[Depends(require_change_approve)],
)
async def approve_shift_change_request(
    request_id: uuid.UUID,
    payload: Optional[ShiftChangeRequestAction] = None,
    claims: Annotated[dict, Depends(require_change_approve)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    reviewer_id = _get_user_id(claims)
    req = await ShiftManagementService(db).approve_change_request(
        request_id=request_id,
        company_id=company_id,
        reviewed_by=reviewer_id,
        note=payload.note if payload else None,
        reviewer_role=_get_role(claims),
    )
    s_map = await _load_shift_names_for_request(db, company_id, req)
    return APIResponse[dict](
        success=True,
        message="Shift change request approved.",
        data=_serialize_change_request_model(req, s_map),
        errors=None,
    )


@router.post(
    "/shifts/change-requests/{request_id}/reject",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Reject a shift change request (Admin or reporting Manager)",
    dependencies=[Depends(require_change_approve)],
)
async def reject_shift_change_request(
    request_id: uuid.UUID,
    payload: ShiftChangeRejectRequest,
    claims: Annotated[dict, Depends(require_change_approve)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    reviewer_id = _get_user_id(claims)
    req = await ShiftManagementService(db).reject_change_request(
        request_id=request_id,
        company_id=company_id,
        reviewed_by=reviewer_id,
        note=payload.note,
        reviewer_role=_get_role(claims),
    )
    s_map = await _load_shift_names_for_request(db, company_id, req)
    return APIResponse[dict](
        success=True,
        message="Shift change request rejected.",
        data=_serialize_change_request_model(req, s_map),
        errors=None,
    )


@router.post(
    "/shifts/change-requests/{request_id}/cancel",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Cancel own pending shift change request",
    dependencies=[Depends(require_change_self)],
)
async def cancel_shift_change_request(
    request_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_change_self)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    user_id = _get_user_id(claims)
    emp = (
        await db.execute(
            select(Employee).where(
                Employee.user_id == user_id,
                Employee.company_id == company_id,
                Employee.is_deleted == False,
            )
        )
    ).scalars().first()
    if not emp:
        raise AppException(message="Employee profile not found.", status_code=404)
    req = await ShiftManagementService(db).cancel_change_request(
        request_id=request_id,
        employee_id=emp.id,
        company_id=company_id,
        cancelled_by=user_id,
    )
    return APIResponse[dict](
        success=True,
        message="Shift change request cancelled.",
        data=_serialize_change_request_model(req),
        errors=None,
    )


@router.post(
    "/shifts/change-requests/{request_id}/withdraw",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Withdraw own pending shift change request (R07)",
    dependencies=[Depends(require_change_self)],
)
async def withdraw_shift_change_request(
    request_id: uuid.UUID,
    payload: Optional[ShiftChangeRequestAction] = None,
    claims: Annotated[dict, Depends(require_change_self)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    user_id = _get_user_id(claims)
    emp = (
        await db.execute(
            select(Employee).where(
                Employee.user_id == user_id,
                Employee.company_id == company_id,
                Employee.is_deleted == False,
            )
        )
    ).scalars().first()
    if not emp:
        raise AppException(message="Employee profile not found.", status_code=404)
    req = await ShiftManagementService(db).withdraw_change_request(
        request_id=request_id,
        employee_id=emp.id,
        company_id=company_id,
        actor_user_id=user_id,
        reason=payload.note if payload else None,
    )
    return APIResponse[dict](
        success=True,
        message="Shift change request withdrawn.",
        data=_serialize_change_request_model(req),
        errors=None,
    )


async def _authorize_employee_view(
    db: AsyncSession, company_id: uuid.UUID, target_employee_id: uuid.UUID, claims: dict
) -> Employee:
    extract_verified_tenant_context(claims)
    emp = (
        await db.execute(
            select(Employee).where(
                Employee.id == target_employee_id,
                Employee.company_id == company_id,
                Employee.is_deleted == False,
            )
        )
    ).scalars().first()
    if not emp:
        raise AppException(message="Employee not found in this company.", status_code=404)

    await assert_manager_team_scope(db, company_id, claims, target_employee_id, allow_self=True)
    return emp


@router.get(
    "/shifts/employees/{employee_id}/assignments",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List effective-dated shift assignments for an employee",
    dependencies=[Depends(require_schedule_read)],
)
async def get_employee_shift_assignments(
    employee_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_schedule_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    await _authorize_employee_view(db, company_id, employee_id, claims)
    items = await ShiftManagementService(db).get_employee_assignments(employee_id, company_id)
    return APIResponse[dict](
        success=True,
        message="Employee shift assignments retrieved.",
        data={"employee_id": str(employee_id), "total": len(items), "items": items},
        errors=None,
    )


@router.get(
    "/shifts/employees/{employee_id}/schedule",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get employee current and upcoming shift schedule using unified calculation engine",
    dependencies=[Depends(require_schedule_read)],
)
async def get_employee_shift_schedule(
    employee_id: uuid.UUID,
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    page: int = Query(1, ge=1),
    limit: Optional[int] = Query(None, ge=1, le=90),
    claims: Annotated[dict, Depends(require_schedule_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    emp = await _authorize_employee_view(db, company_id, employee_id, claims)
    comp_tz = await get_company_tz(db, str(company_id))
    tz = await get_employee_tz(db, emp, fallback_company_tz=comp_tz)
    today = company_today(tz)
    s_date = start_date or today
    e_date = end_date or (s_date + timedelta(days=30))
    if s_date > e_date:
        s_date, e_date = e_date, s_date
    if (e_date - s_date).days > 366:
        raise AppException(message="Schedule range cannot exceed 366 days.", status_code=400)

    resolved_days = await ShiftService(db).resolve_range(emp, s_date, e_date, tz=tz)
    items = []
    has_assigned_shift = False
    for rs in resolved_days:
        if not rs.is_unassigned:
            has_assigned_shift = True
        no_win = rs.is_off or rs.is_holiday or rs.is_unassigned
        items.append(
            {
                "date": rs.business_date.isoformat(),
                "shift_id": str(rs.shift_id) if rs.shift_id else None,
                "shift_code": rs.shift_code,
                "shift_name": rs.holiday_name if rs.is_holiday and rs.holiday_name else rs.shift_name,
                "start_time": None if no_win else rs.start_dt.astimezone(tz).strftime("%H:%M"),
                "end_time": None if no_win else rs.end_dt.astimezone(tz).strftime("%H:%M"),
                "is_off": rs.is_off,
                "is_holiday": rs.is_holiday,
                "holiday_name": rs.holiday_name,
                "is_overnight": rs.is_overnight,
                "is_unassigned": rs.is_unassigned,
                "source": rs.source,
                "shift_version": rs.shift_version,
                "night_premium_percent": str(rs.night_premium_percent),
                "leave_duration_type": rs.leave_duration_type,
                "working_hours": 0.0 if no_win else rs.scheduled_gross_hours,
            }
        )
    eff_limit = limit or max(1, len(items))
    paged = items[(page - 1) * eff_limit : (page - 1) * eff_limit + eff_limit] if limit is not None else items
    return APIResponse[dict](
        success=True,
        message="Employee schedule retrieved." if has_assigned_shift else "Employee has no assigned shift.",
        data={
            "employee_id": str(emp.id),
            "employee_name": f"{emp.first_name} {emp.last_name}".strip(),
            "timezone": tz.key,
            "has_assigned_shift": has_assigned_shift,
            "start_date": s_date.isoformat(),
            "end_date": e_date.isoformat(),
            "total": len(items),
            "page": page,
            "limit": eff_limit,
            "schedule": paged,
        },
        errors=None,
    )


# Parameterized /{shift_id} routes below


@router.get(
    "/shifts/{shift_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get shift by ID (Admin and Managers)",
    dependencies=[Depends(require_shift_read)],
)
async def get_shift(
    shift_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_shift_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    service = ShiftManagementService(db)
    shift = await service.get_shift(shift_id, company_id)
    if not shift:
        raise AppException(message="Shift not found.", status_code=status.HTTP_404_NOT_FOUND)
    counts = await service._batch_assigned_counts(company_id, [shift])
    return APIResponse[dict](
        success=True,
        message="Shift retrieved.",
        data=_serialize_shift(shift, emp_count=counts.get(shift.id, 0)),
        errors=None,
    )


@router.put(
    "/shifts/{shift_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Update shift (Admin)",
    dependencies=[Depends(require_shift_manage)],
)
async def update_shift(
    shift_id: uuid.UUID,
    payload: ShiftUpdate,
    claims: Annotated[dict, Depends(require_shift_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Update shift via ShiftManagementService creating an effective-dated ShiftVersion snapshot."""
    company_id = _get_company_id(claims)
    user_id = _get_user_id(claims)
    service = ShiftManagementService(db)
    updates = payload.model_dump(
        exclude_unset=True,
        exclude={"effective_from", "change_reason", "allow_retroactive"},
    )
    shift = await service.update_shift(
        shift_id=shift_id,
        company_id=company_id,
        updated_by=user_id,
        effective_from=payload.effective_from,
        change_reason=payload.change_reason,
        allow_retroactive=payload.allow_retroactive,
        actor_role=_get_role(claims),
        **updates,
    )
    counts = await service._batch_assigned_counts(company_id, [shift])
    return APIResponse[dict](
        success=True,
        message="Shift updated.",
        data=_serialize_shift(shift, emp_count=counts.get(shift.id, 0)),
        errors=None,
    )


@router.patch(
    "/shifts/{shift_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Partially update shift (Admin)",
    dependencies=[Depends(require_shift_manage)],
)
async def patch_shift(
    shift_id: uuid.UUID,
    payload: ShiftUpdate,
    claims: Annotated[dict, Depends(require_shift_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    return await update_shift(shift_id, payload, claims, db)


@router.delete(
    "/shifts/{shift_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Safely delete shift with comprehensive reference check or atomic reassignment (Admin)",
    dependencies=[Depends(require_shift_delete)],
)
async def delete_shift(
    shift_id: uuid.UUID,
    reassign_to: Optional[uuid.UUID] = Query(None, description="Target active shift to atomically reassign references"),
    claims: Annotated[dict, Depends(require_shift_delete)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    user_id = _get_user_id(claims)
    res = await ShiftManagementService(db).delete_shift(
        shift_id=shift_id,
        company_id=company_id,
        reassign_to=reassign_to,
        deleted_by=user_id,
    )
    return APIResponse[dict](
        success=True,
        message="Shift deleted.",
        data=res,
        errors=None,
    )


@router.post(
    "/shifts/{shift_id}/archive",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Archive (deactivate) shift preserving historical versions and assignments (Admin)",
    dependencies=[Depends(require_shift_manage)],
)
async def archive_shift(
    shift_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_shift_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    service = ShiftManagementService(db)
    shift = await service.archive_shift(shift_id, company_id, actor_id=_get_user_id(claims))
    counts = await service._batch_assigned_counts(company_id, [shift])
    return APIResponse[dict](
        success=True,
        message="Shift archived.",
        data=_serialize_shift(shift, emp_count=counts.get(shift.id, 0)),
        errors=None,
    )


@router.post(
    "/shifts/{shift_id}/deactivate",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Safely deactivate shift preserving historical schedules and payroll snapshots (R09)",
    dependencies=[Depends(require_shift_manage)],
)
async def deactivate_shift(
    shift_id: uuid.UUID,
    payload: Optional[ShiftDeactivateRequest] = None,
    claims: Annotated[dict, Depends(require_shift_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    service = ShiftManagementService(db)
    shift = await service.deactivate_shift(
        shift_id, company_id, actor_id=_get_user_id(claims), reason=payload.reason if payload else None
    )
    counts = await service._batch_assigned_counts(company_id, [shift])
    return APIResponse[dict](
        success=True,
        message="Shift deactivated.",
        data=_serialize_shift(shift, emp_count=counts.get(shift.id, 0)),
        errors=None,
    )


@router.post(
    "/shifts/{shift_id}/reassign",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Reassign employees from one shift to a replacement shift (R09)",
    dependencies=[Depends(require_shift_manage)],
)
async def reassign_shift(
    shift_id: uuid.UUID,
    payload: ShiftReassignRequest,
    claims: Annotated[dict, Depends(require_shift_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    if not is_org_wide_roster_operator(claims):
        raise AppException(
            message="Organization-wide shift reassignment requires organization-level access.",
            status_code=403,
        )
    res = await ShiftManagementService(db).reassign_shift(
        source_shift_id=shift_id,
        target_shift_id=payload.target_shift_id,
        company_id=company_id,
        actor_id=_get_user_id(claims),
        effective_date=payload.effective_date,
        deactivate_source=payload.deactivate_source,
    )
    return APIResponse[dict](
        success=True,
        message="Employees reassigned to replacement shift.",
        data=res,
        errors=None,
    )


@router.post(
    "/shifts/{shift_id}/restore",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Restore archived or deleted shift (Admin)",
    dependencies=[Depends(require_shift_manage)],
)
async def restore_shift(
    shift_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_shift_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    service = ShiftManagementService(db)
    shift = await service.restore_shift(shift_id, company_id, actor_id=_get_user_id(claims))
    counts = await service._batch_assigned_counts(company_id, [shift])
    return APIResponse[dict](
        success=True,
        message="Shift restored.",
        data=_serialize_shift(shift, emp_count=counts.get(shift.id, 0)),
        errors=None,
    )


@router.get(
    "/shifts/{shift_id}/versions",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List effective-dated configuration versions of a shift (Admin and Managers)",
    dependencies=[Depends(require_shift_read)],
)
async def list_shift_versions(
    shift_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_shift_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    versions = await ShiftManagementService(db).list_shift_versions(shift_id, company_id)
    return APIResponse[dict](
        success=True,
        message="Shift versions retrieved.",
        data={
            "shift_id": str(shift_id),
            "total": len(versions),
            "items": [_serialize_shift_version(v) for v in versions],
        },
        errors=None,
    )


@router.post(
    "/shifts/{shift_id}/assign",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Assign shift to employees with overlap and overnight double-booking checks (Admin)",
    dependencies=[Depends(require_shift_manage)],
)
async def assign_shift_to_employees(
    shift_id: uuid.UUID,
    payload: ShiftAssignRequest,
    claims: Annotated[dict, Depends(require_shift_manage)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    if not is_org_wide_roster_operator(claims):
        for target_emp_id in payload.employee_ids:
            await assert_manager_team_scope(db, company_id, claims, target_emp_id)
    res = await ShiftManagementService(db).assign_shift(
        company_id=company_id,
        shift_id=shift_id,
        employee_ids=payload.employee_ids,
        effective_date=payload.effective_date,
        effective_to=payload.effective_to,
        is_temporary=payload.is_temporary,
        reason=payload.reason,
        assigned_by=_get_user_id(claims),
        notes=payload.notes,
        strict_conflicts=payload.strict_conflicts,
    )
    return APIResponse[dict](
        success=True,
        message=f"Assigned shift to {res['assigned_count']} employee(s).",
        data={
            "assigned_count": res["assigned_count"],
            "skipped": [
                {
                    "employee_id": str(item["employee_id"]),
                    "reason": item["reason"],
                    "detail": item.get("detail"),
                }
                for item in res["skipped"]
            ],
            "effective_date": res["effective_date"].isoformat(),
            "effective_to": res["effective_to"].isoformat() if res.get("effective_to") else None,
        },
        errors=None,
    )


@router.get(
    "/shifts/{shift_id}/employees",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List currently and upcoming assigned employees for a shift (Admin and Managers)",
    dependencies=[Depends(require_shift_read)],
)
async def get_shift_assigned_employees(
    shift_id: uuid.UUID,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    claims: Annotated[dict, Depends(require_shift_read)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    company_id = _get_company_id(claims)
    allowed_ids = None
    if not is_org_wide_roster_operator(claims):
        allowed_ids = await get_authorized_manager_employee_ids(db, company_id, _get_user_id(claims)) or set()
    items, total = await ShiftManagementService(db).get_assigned_employees(
        shift_id=shift_id,
        company_id=company_id,
        page=page,
        limit=limit,
        allowed_employee_ids=allowed_ids,
    )
    serialized = [
        {
            "id": str(it["id"]),
            "assignment_id": str(it["assignment_id"]),
            "employee_id": it["employee_id"],
            "first_name": it["first_name"],
            "last_name": it["last_name"],
            "department": it["department"],
            "designation": it["designation"],
            "branch": it["branch"],
            "effective_from": it["effective_from"].isoformat(),
            "effective_to": it["effective_to"].isoformat() if it["effective_to"] else None,
        }
        for it in items
    ]
    return APIResponse[dict](
        success=True,
        message="Assigned employees retrieved.",
        data={"items": serialized, "total": total, "page": page, "limit": limit},
        errors=None,
    )
