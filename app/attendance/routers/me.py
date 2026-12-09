"""Daily Face Attendance current employee status router."""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import String, and_, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.services.roster_rbac import (
    ROSTER_CHANGE_SELF,
    ROSTER_SCHEDULE_SELF,
    extract_verified_tenant_context,
    require_roster_permission,
)
from app.db.database import get_db_session
from app.db.base import Base
from app.attendance.services.access_scope import require_attendance_role as get_current_user_claims
from app.attendance.schemas.response import AttendanceTodayResponse
from app.attendance.services.history_service import AttendanceHistoryService
from app.models.employee import Employee
from app.models.shift import Shift
from app.models.shift_plan import (
    ShiftPlan,
    ShiftPlanEntry,
    ShiftPlanSource,
    ShiftPlanStatus,
    EntryApprovalStatus,
    ShiftType,
)

logger = logging.getLogger(__name__)

router = APIRouter()


require_schedule_self = require_roster_permission(ROSTER_SCHEDULE_SELF)
require_change_self = require_roster_permission(ROSTER_CHANGE_SELF)


def _get_user_id(claims: dict) -> uuid.UUID:
    uid, _, _ = extract_verified_tenant_context(claims)
    return uid


def _get_company_id(claims: dict) -> uuid.UUID:
    _, co_id, _ = extract_verified_tenant_context(claims)
    return co_id


def _to_time(val: object) -> Optional[time]:
    """Safely convert time/datetime/string value to datetime.time, or return None."""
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


def _format_time(time_obj: object) -> Optional[str]:
    parsed = _to_time(time_obj)
    if parsed is None:
        return None
    return parsed.strftime("%H:%M")


# ── Shift Schedule ────────────────────────────────────────────────────────────

class ShiftScheduleItem(BaseModel):
    date: date
    shift_id: Optional[uuid.UUID] = None
    shift_code: Optional[str] = None
    shift_name: str
    shift_type: str
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    is_off: bool
    is_holiday: bool = False
    holiday_name: Optional[str] = None
    is_overnight: bool
    is_unassigned: bool = False
    source: str
    shift_version: Optional[int] = None
    night_premium_percent: str = "0.00"
    leave_duration_type: Optional[str] = None
    duration_hours: float


class ShiftScheduleResponse(BaseModel):
    employee_id: uuid.UUID
    employee_name: str
    timezone: str
    has_assigned_shift: bool
    current_shift: Optional[str] = None
    total: int
    page: int = 1
    limit: int = 31
    schedule: list[ShiftScheduleItem]


@router.get(
    "/shifts/me/schedule",
    status_code=status.HTTP_200_OK,
    response_model=dict,
    summary="Get authenticated employee's shift schedule",
    dependencies=[Depends(require_schedule_self)],
)
async def get_my_shift_schedule(
    start_date: Optional[date] = Query(None, description="Start date (defaults to today in employee timezone)"),
    end_date: Optional[date] = Query(None, description="End date (defaults to start_date + 30 days)"),
    page: int = Query(1, ge=1),
    limit: Optional[int] = Query(None, ge=1, le=90),
    claims: Annotated[dict, Depends(require_schedule_self)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> dict:
    """Get shift schedule for the authenticated employee (R02, R04, R05, R08, R10)."""
    user_id = _get_user_id(claims)
    company_id = _get_company_id(claims)

    emp_stmt = select(Employee).where(
        Employee.user_id == user_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    employee = (await db.execute(emp_stmt)).scalars().first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    from app.attendance.services.shift_service import ShiftService
    from app.attendance.utils.timezone import company_today, get_company_tz, get_employee_tz

    comp_tz = await get_company_tz(db, str(company_id))
    tz = await get_employee_tz(db, employee, fallback_company_tz=comp_tz)
    today = company_today(tz)
    s_date = start_date or today
    e_date = end_date or (s_date + timedelta(days=30))

    if s_date > e_date:
        s_date, e_date = e_date, s_date
    if (e_date - s_date).days > 366:
        raise HTTPException(status_code=400, detail="Schedule query range cannot exceed 366 days.")

    resolved_days = await ShiftService(db).resolve_range(employee, s_date, e_date, tz=tz)
    schedule_all: list[ShiftScheduleItem] = []
    has_assigned_shift = False
    active_shift_name: Optional[str] = None
    for rs in resolved_days:
        local_start = rs.start_dt.astimezone(tz)
        local_end = rs.end_dt.astimezone(tz)
        if not rs.is_unassigned:
            has_assigned_shift = True
            if rs.business_date == today and not rs.is_off and not rs.is_holiday:
                active_shift_name = rs.shift_name
        if rs.is_holiday:
            shift_type_val = "HOLIDAY"
        elif rs.is_off:
            shift_type_val = "LEAVE" if rs.off_reason == "leave" else "OFF"
        elif rs.is_unassigned:
            shift_type_val = "UNASSIGNED"
        elif rs.night_shift:
            shift_type_val = "NIGHT"
        else:
            shift_type_val = "DAY"
        no_window = rs.is_off or rs.is_holiday or rs.is_unassigned
        start_str = None if no_window else local_start.strftime("%H:%M")
        end_str = None if no_window else local_end.strftime("%H:%M")
        schedule_all.append(
            ShiftScheduleItem(
                date=rs.business_date,
                shift_id=rs.shift_id,
                shift_code=rs.shift_code,
                shift_name=rs.holiday_name if rs.is_holiday and rs.holiday_name else rs.shift_name,
                shift_type=shift_type_val,
                start_time=start_str,
                end_time=end_str,
                is_off=rs.is_off,
                is_holiday=rs.is_holiday,
                holiday_name=rs.holiday_name,
                is_overnight=rs.is_overnight,
                is_unassigned=rs.is_unassigned,
                source=rs.source,
                shift_version=rs.shift_version,
                night_premium_percent=str(rs.night_premium_percent),
                leave_duration_type=rs.leave_duration_type,
                duration_hours=0.0 if no_window else rs.scheduled_gross_hours,
            )
        )

    eff_limit = limit or max(1, len(schedule_all))
    offset = (page - 1) * eff_limit
    paged_schedule = schedule_all[offset : offset + eff_limit] if limit is not None else schedule_all

    first_name = employee.first_name or ""
    last_name = employee.last_name or ""
    employee_name = f"{first_name} {last_name}".strip()

    return {
        "success": True,
        "message": (
            "Shift schedule retrieved successfully."
            if has_assigned_shift
            else "No shift currently assigned."
        ),
        "data": ShiftScheduleResponse(
            employee_id=employee.id,
            employee_name=employee_name,
            timezone=tz.key,
            has_assigned_shift=has_assigned_shift,
            current_shift=active_shift_name or (employee.shift if has_assigned_shift else None),
            total=len(schedule_all),
            page=page,
            limit=eff_limit,
            schedule=paged_schedule,
        ).model_dump(mode="json"),
        "error": None,
    }


# ── Shift Change Requests ────────────────────────────────────────────────────

from app.attendance.schemas.shift import ShiftChangeRequestCreate as HardenedShiftChangeRequestCreate


@router.get("/shifts/change-requests/my", response_model=dict, dependencies=[Depends(require_change_self)])
async def list_my_shift_change_requests(
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
    claims: Annotated[dict, Depends(require_change_self)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> dict:
    """Return only shift change requests created by the signed-in employee."""
    from app.attendance.services.shift_management_service import ShiftManagementService

    company_id = _get_company_id(claims)
    employee = (
        await db.execute(
            select(Employee).where(
                Employee.user_id == _get_user_id(claims),
                Employee.company_id == company_id,
                Employee.is_deleted == False,
            )
        )
    ).scalar_one_or_none()
    if employee is None:
        return {"success": True, "data": {"items": [], "total": 0, "page": page, "limit": limit}}

    items, total = await ShiftManagementService(db).list_my_change_requests(
        employee_id=employee.id,
        company_id=company_id,
        page=page,
        limit=limit,
    )
    return {
        "success": True,
        "data": {"items": items, "total": total, "page": page, "limit": limit},
    }


@router.post(
    "/shifts/change-requests",
    status_code=status.HTTP_201_CREATED,
    response_model=dict,
    summary="Submit shift change request (stored separately until approved)",
    dependencies=[Depends(require_change_self)],
)
async def create_shift_change_request(
    payload: HardenedShiftChangeRequestCreate,
    claims: Annotated[dict, Depends(require_change_self)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> dict:
    """Submit a pending shift change request without modifying existing approved rosters."""
    from app.attendance.services.shift_management_service import ShiftManagementService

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
    ).scalar_one_or_none()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    eff_date = payload.effective_date or payload.start_date
    service = ShiftManagementService(db)
    req = await service.create_change_request(
        company_id=company_id,
        employee_id=employee.id,
        requested_shift_id=payload.requested_shift_id,
        effective_date=eff_date,
        reason=payload.reason,
        end_date=payload.end_date,
        target_roster_entry_id=payload.target_roster_entry_id,
        actor_user_id=user_id,
    )
    req_shift = await service.get_shift(req.requested_shift_id, company_id)

    end_bound = req.end_date or req.effective_date
    dates_requested = [
        (req.effective_date + timedelta(days=i)).isoformat()
        for i in range((end_bound - req.effective_date).days + 1)
    ]

    return {
        "success": True,
        "message": f"Shift change request submitted for {len(dates_requested)} day(s) pending approval.",
        "data": {
            "id": str(req.id),
            "employee_id": str(employee.id),
            "employee_name": f"{employee.first_name} {employee.last_name}".strip(),
            "current_shift": employee.shift,
            "requested_shift_id": str(req.requested_shift_id),
            "requested_shift_name": req_shift.name if req_shift else None,
            "effective_date": req.effective_date.isoformat(),
            "start_date": req.effective_date.isoformat(),
            "end_date": req.end_date.isoformat() if req.end_date else None,
            "reason": req.reason,
            "status": req.status.lower(),
            "requested_at": (req.created_at or datetime.now(timezone.utc)).isoformat(),
            "dates_requested": dates_requested,
        },
        "error": None,
    }


# ── Existing Endpoint ────────────────────────────────────────────────────────

@router.get(
    "/face/me",
    status_code=status.HTTP_200_OK,
    summary="Get today's real attendance, shift, break, and biometric status for current employee",
    dependencies=[Depends(require_schedule_self)],
)
async def get_today_punch_state(
    claims: Annotated[dict, Depends(require_schedule_self)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Retrieve verified attendance, shift timings, break sessions, and face enrollment state."""
    user_id = _get_user_id(claims)
    service = AttendanceHistoryService(db)
    result = await service.get_today_attendance(user_id)

    # Validate against response schema
    validated = AttendanceTodayResponse(**result)

    return {
        "success": True,
        "message": result.get("message", "Today's punch status retrieved."),
        "data": validated.model_dump(mode="json"),
        "error": None,
    }
