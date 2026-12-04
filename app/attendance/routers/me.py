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

from app.core.rbac import require_tenant_employee_or_above
from app.db.database import get_db_session
from app.db.base import Base
from app.middleware.auth import get_current_user_claims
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


def _get_user_id(claims: dict) -> uuid.UUID:
    sub = claims.get("sub")
    if not sub:
        raise HTTPException(status_code=403, detail="User ID missing from claims")
    try:
        return uuid.UUID(str(sub))
    except ValueError:
        raise HTTPException(status_code=403, detail="Invalid user ID in claims")


def _get_company_id(claims: dict) -> uuid.UUID:
    company_id_str = claims.get("company_id")
    if not company_id_str:
        raise HTTPException(status_code=403, detail="Company context missing")
    try:
        return uuid.UUID(str(company_id_str))
    except ValueError:
        raise HTTPException(status_code=403, detail="Invalid company ID in claims")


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
    shift_name: str
    shift_type: str
    start_time: Optional[str]
    end_time: Optional[str]
    is_off: bool
    is_overnight: bool
    duration_hours: float


class ShiftScheduleResponse(BaseModel):
    employee_id: uuid.UUID
    employee_name: str
    current_shift: Optional[str]
    schedule: list[ShiftScheduleItem]


@router.get(
    "/shifts/me/schedule",
    status_code=status.HTTP_200_OK,
    response_model=dict,
    summary="Get authenticated employee's shift schedule",
)
async def get_my_shift_schedule(
    start_date: Optional[date] = Query(None, description="Start date (defaults to today)"),
    end_date: Optional[date] = Query(None, description="End date (defaults to start_date + 30 days)"),
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> dict:
    """Get shift schedule for the authenticated employee with shift details."""
    user_id = _get_user_id(claims)
    company_id = _get_company_id(claims)

    # Get employee
    emp_stmt = select(Employee).where(
        Employee.user_id == user_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    emp_res = await db.execute(emp_stmt)
    employee = emp_res.scalars().first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    from app.attendance.services.shift_service import ShiftService
    from app.attendance.utils.timezone import company_today, get_company_tz, get_employee_tz

    comp_tz = await get_company_tz(db, str(company_id))
    tz = await get_employee_tz(db, employee, fallback_company_tz=comp_tz)
    today = company_today(tz)
    if start_date is None:
        start_date = today
    if end_date is None:
        end_date = start_date + timedelta(days=30)

    if start_date > end_date:
        start_date, end_date = end_date, start_date

    resolved_days = await ShiftService(db).resolve_range(employee, start_date, end_date, tz=tz)
    schedule = []
    for rs in resolved_days:
        local_start = rs.start_dt.astimezone(tz)
        local_end = rs.end_dt.astimezone(tz)
        shift_type_val = "HOLIDAY" if rs.is_holiday else ("OFF" if rs.is_off else ("NIGHT" if rs.night_shift else "DAY"))
        start_str = None if (rs.is_off or rs.is_holiday) else local_start.strftime("%H:%M")
        end_str = None if (rs.is_off or rs.is_holiday) else local_end.strftime("%H:%M")
        schedule.append(ShiftScheduleItem(
            date=rs.business_date,
            shift_name=rs.holiday_name if rs.is_holiday and rs.holiday_name else rs.shift_name,
            shift_type=shift_type_val,
            start_time=start_str,
            end_time=end_str,
            is_off=rs.is_off,
            is_overnight=rs.is_overnight,
            duration_hours=0.0 if (rs.is_off or rs.is_holiday) else rs.scheduled_gross_hours,
        ))

    current_shift = employee.shift
    first_name = employee.first_name or ""
    last_name = employee.last_name or ""
    employee_name = f"{first_name} {last_name}".strip()

    return {
        "success": True,
        "message": "Shift schedule retrieved successfully.",
        "data": ShiftScheduleResponse(
            employee_id=employee.id,
            employee_name=employee_name,
            current_shift=current_shift,
            schedule=schedule,
        ).model_dump(mode="json"),
        "error": None,
    }


# ── Shift Change Requests ────────────────────────────────────────────────────

from app.attendance.schemas.shift import ShiftChangeRequestCreate as HardenedShiftChangeRequestCreate


@router.get("/shifts/change-requests/my", response_model=dict)
async def list_my_shift_change_requests(
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)] = None,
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
)
async def create_shift_change_request(
    payload: HardenedShiftChangeRequestCreate,
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)] = None,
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
)
async def get_today_punch_state(
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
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
