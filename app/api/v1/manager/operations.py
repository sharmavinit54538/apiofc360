"""Manager Operations API routes (/api/v1/manager/shifts/*, /attendance*, /calendar)."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response, status
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.manager.approvals import (
    _require_manager_or_admin,
    _resolve_company_id,
    _resolve_manager_team_ids,
)
from app.attendance.schemas.response import AttendanceResponse
from app.attendance.schemas.shift import ShiftChangeRejectRequest, ShiftChangeRequestAction
from app.attendance.services.history_service import AttendanceHistoryService
from app.attendance.services.roster_rbac import canonical_roster_role, is_org_wide_roster_operator
from app.attendance.services.shift_management_service import ShiftManagementService
from app.attendance.services.shift_service import ShiftService
from app.attendance.utils.timezone import company_today, get_company_tz, get_employee_tz
from app.core.exceptions import AppException
from app.core.rbac import RoleEnum, normalize_operational_role
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.employee import Employee
from app.models.leave import LeaveRequest
from app.models.performance import EmployeePerformanceGoal, PerformanceReview, TrainingAssignment
from app.models.timesheet import Timesheet
from app.schemas.auth import APIResponse
from app.schemas.core_modules.attendance import AttendanceRegularizationActionRequest
from app.schemas.timesheet import TimesheetApprovalRequest, TimesheetResponse
from app.services.calendar_service import CalendarService, get_calendar_service
from app.services.core_modules.attendance_service import AttendanceCoreService
from app.services.timesheet_service import TimesheetService

router = APIRouter(prefix="/manager", tags=["Manager Operations"])


def _user_uuid(claims: dict) -> uuid.UUID:
    raw = claims.get("sub")
    if not raw:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid user association.")
    return uuid.UUID(str(raw))


async def _get_scoped_employees(
    db: AsyncSession,
    company_id: uuid.UUID,
    user_id: uuid.UUID,
    role: str,
    employee_id: Optional[uuid.UUID] = None,
) -> List[Employee]:
    """Return active employees scoped to the manager's team (or whole company for HR Admin/Executive)."""
    conds = [
        Employee.company_id == company_id,
        Employee.is_deleted == False,  # noqa: E712
        Employee.is_active == True,  # noqa: E712
    ]
    if role == RoleEnum.MANAGER.value:
        team_ids = await _resolve_manager_team_ids(db, company_id, user_id)
        if not team_ids:
            return []
        conds.append(Employee.id.in_(team_ids))
    if employee_id is not None:
        conds.append(Employee.id == employee_id)
    stmt = (
        select(Employee)
        .where(and_(*conds))
        .order_by(Employee.first_name.asc(), Employee.last_name.asc())
        .limit(200)
    )
    return list((await db.execute(stmt)).scalars().all())


# ── Manager Shifts ──────────────────────────────────────────────────────────

@router.get(
    "/shifts/schedule",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Get team shift schedule for manager",
)
async def get_manager_shifts_schedule(
    start_date: Optional[date] = Query(None, description="Start date (YYYY-MM-DD)"),
    end_date: Optional[date] = Query(None, description="End date (YYYY-MM-DD)"),
    employee_id: Optional[uuid.UUID] = Query(None, description="Optional team member filter"),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    company_id = _resolve_company_id(claims)
    role = _require_manager_or_admin(claims)
    user_id = _user_uuid(claims)

    comp_tz = await get_company_tz(db, str(company_id))
    today = company_today(comp_tz)
    s_date = start_date or today
    e_date = end_date or (s_date + timedelta(days=6))
    if s_date > e_date:
        s_date, e_date = e_date, s_date
    if (e_date - s_date).days > 90:
        raise AppException(message="Schedule range cannot exceed 90 days.", status_code=400)

    employees = await _get_scoped_employees(db, company_id, user_id, role, employee_id=employee_id)
    shift_svc = ShiftService(db)
    items: List[Dict[str, Any]] = []

    for emp in employees:
        emp_tz = await get_employee_tz(db, emp, fallback_company_tz=comp_tz)
        resolved_days = await shift_svc.resolve_range(emp, s_date, e_date, tz=emp_tz)
        daily_schedule = []
        primary_shift_id = None
        primary_shift_name = None
        for rs in resolved_days:
            if primary_shift_id is None and rs.shift_id is not None:
                primary_shift_id = str(rs.shift_id)
                primary_shift_name = rs.shift_name
            rs_date = getattr(rs, "business_date", None) or getattr(rs, "date", None)
            rs_start = getattr(rs, "start_dt", None) or getattr(rs, "start_time", None)
            rs_end = getattr(rs, "end_dt", None) or getattr(rs, "end_time", None)
            daily_schedule.append({
                "date": rs_date.isoformat() if rs_date else None,
                "shift_id": str(rs.shift_id) if rs.shift_id else None,
                "shift_name": rs.shift_name,
                "start_time": rs_start.strftime("%H:%M") if rs_start else None,
                "end_time": rs_end.strftime("%H:%M") if rs_end else None,
                "is_week_off": getattr(rs, "is_off", getattr(rs, "is_week_off", False)),
                "is_holiday": getattr(rs, "is_holiday", False),
                "working_hours": rs.scheduled_gross_hours,
            })
        items.append({
            "employee_id": str(emp.id),
            "employee_code": emp.employee_id,
            "employee_name": f"{emp.first_name} {emp.last_name}".strip(),
            "department": emp.department,
            "shift_id": primary_shift_id,
            "shift_name": primary_shift_name,
            "schedule": daily_schedule,
        })

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Manager team shift schedule retrieved.",
        data={
            "start_date": s_date.isoformat(),
            "end_date": e_date.isoformat(),
            "total": len(items),
            "items": items,
        },
    )


@router.get(
    "/shifts/change-requests",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="List team shift change requests for manager",
)
async def get_manager_shift_change_requests(
    status_filter: Optional[str] = Query(None, alias="status", pattern=r"^(PENDING|APPROVED|REJECTED|CANCELLED)$"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    company_id = _resolve_company_id(claims)
    _require_manager_or_admin(claims)
    user_id = _user_uuid(claims)

    manager_user_id = None if is_org_wide_roster_operator(claims) else user_id
    items, total = await ShiftManagementService(db).list_change_requests(
        company_id,
        status=status_filter,
        page=page,
        limit=limit,
        manager_user_id=manager_user_id,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Shift change requests retrieved.",
        data={"items": items, "total": total, "page": page, "limit": limit},
    )


@router.post(
    "/shifts/change-requests/{request_id}/approve",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Approve a team shift change request",
)
async def approve_manager_shift_change_request(
    request_id: uuid.UUID,
    payload: Optional[ShiftChangeRequestAction] = None,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    company_id = _resolve_company_id(claims)
    _require_manager_or_admin(claims)
    reviewer_id = _user_uuid(claims)
    from app.attendance.routers.shifts import _load_shift_names_for_request, _serialize_change_request_model
    req = await ShiftManagementService(db).approve_change_request(
        request_id=request_id,
        company_id=company_id,
        reviewed_by=reviewer_id,
        note=payload.note if payload else None,
        reviewer_role=canonical_roster_role(claims),
    )
    s_map = await _load_shift_names_for_request(db, company_id, req)
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Shift change request approved.",
        data=_serialize_change_request_model(req, s_map),
    )


@router.post(
    "/shifts/change-requests/{request_id}/reject",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Reject a team shift change request",
)
async def reject_manager_shift_change_request(
    request_id: uuid.UUID,
    payload: ShiftChangeRejectRequest,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    company_id = _resolve_company_id(claims)
    _require_manager_or_admin(claims)
    reviewer_id = _user_uuid(claims)
    from app.attendance.routers.shifts import _load_shift_names_for_request, _serialize_change_request_model
    req = await ShiftManagementService(db).reject_change_request(
        request_id=request_id,
        company_id=company_id,
        reviewed_by=reviewer_id,
        note=payload.note,
        reviewer_role=canonical_roster_role(claims),
    )
    s_map = await _load_shift_names_for_request(db, company_id, req)
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Shift change request rejected.",
        data=_serialize_change_request_model(req, s_map),
    )


# ── Manager Attendance & Regularization ─────────────────────────────────────

@router.get(
    "/attendance",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Get team attendance logs for manager",
)
async def get_manager_team_attendance(
    start_date: Optional[date] = Query(None, description="Start date filter (YYYY-MM-DD)"),
    end_date: Optional[date] = Query(None, description="End date filter (YYYY-MM-DD)"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    company_id = _resolve_company_id(claims)
    _require_manager_or_admin(claims)
    user_id = _user_uuid(claims)

    items, total = await AttendanceHistoryService(db).get_team_attendance(
        user_id,
        company_id=company_id,
        page=page,
        limit=limit,
        start_date=start_date,
        end_date=end_date,
    )
    serialized = [AttendanceResponse.model_validate(item).model_dump(mode="json") for item in items]
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Team attendance logs retrieved.",
        data={"page": page, "limit": limit, "total": total, "items": serialized},
    )


@router.get(
    "/attendance/regularization",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Get team attendance regularization requests for manager",
)
async def get_manager_attendance_regularizations(
    status_filter: Optional[str] = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    company_id = _resolve_company_id(claims)
    role = _require_manager_or_admin(claims)
    user_id = _user_uuid(claims)

    employee_ids: Optional[List[uuid.UUID]] = None
    if role == RoleEnum.MANAGER.value:
        team_ids = await _resolve_manager_team_ids(db, company_id, user_id)
        if not team_ids:
            return APIResponse[Dict[str, Any]](
                success=True,
                message="Attendance regularization requests retrieved.",
                data={"items": [], "total": 0, "page": page, "limit": limit},
            )
        employee_ids = list(team_ids)

    res = await AttendanceCoreService(db).list_regularizations(
        company_id=company_id,
        employee_ids=employee_ids,
        status=status_filter,
        page=page,
        limit=limit,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Attendance regularization requests retrieved.",
        data=res,
    )


@router.post(
    "/attendance/regularization/{regularization_id}/review",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Approve or reject a team attendance regularization request",
)
async def review_manager_attendance_regularization(
    regularization_id: uuid.UUID,
    payload: AttendanceRegularizationActionRequest,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    company_id = _resolve_company_id(claims)
    _require_manager_or_admin(claims)
    reviewer_id = _user_uuid(claims)
    decision = {"APPROVE": "APPROVED", "REJECT": "REJECTED"}.get(payload.action.upper(), payload.action.upper())
    req = await AttendanceCoreService(db).review_regularization(
        regularization_id,
        decision=decision,
        reviewer_id=reviewer_id,
        reviewer_role=normalize_operational_role(claims),
        reviewer_company_id=company_id,
        remarks=payload.remarks,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message=f"Regularization request {req.status.lower()}.",
        data={"id": str(req.id), "status": req.status},
    )


# ── Manager Calendar ────────────────────────────────────────────────────────

@router.get(
    "/calendar",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Get manager team calendar (events, holidays, approved team leaves)",
)
async def get_manager_calendar(
    start_date: Optional[date] = Query(None, description="Start date (YYYY-MM-DD)"),
    end_date: Optional[date] = Query(None, description="End date (YYYY-MM-DD)"),
    event_type: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    calendar_service: CalendarService = Depends(get_calendar_service),
) -> APIResponse[Dict[str, Any]]:
    company_id = _resolve_company_id(claims)
    role = _require_manager_or_admin(claims)
    user_id = _user_uuid(claims)

    comp_tz = await get_company_tz(db, str(company_id))
    today = company_today(comp_tz)
    s_date = start_date or today.replace(day=1)
    if end_date:
        e_date = end_date
    else:
        next_month = (s_date.replace(day=28) + timedelta(days=4)).replace(day=1)
        e_date = next_month - timedelta(days=1)

    events = await calendar_service.list_events(
        company_id,
        event_type=event_type,
        department=department,
        start_date=s_date,
        end_date=e_date,
    )
    holidays = await calendar_service.list_holidays(
        company_id,
        department=department,
        year=s_date.year,
    )

    # Team approved leaves overlapping [s_date, e_date]
    team_ids: Optional[set[uuid.UUID]] = None
    if role == RoleEnum.MANAGER.value:
        team_ids = await _resolve_manager_team_ids(db, company_id, user_id)

    team_leaves: List[Dict[str, Any]] = []
    if team_ids is None or team_ids:
        leave_conds = [
            Employee.company_id == company_id,
            Employee.is_deleted == False,  # noqa: E712
            LeaveRequest.status == "APPROVED",
            LeaveRequest.start_date <= e_date,
            LeaveRequest.end_date >= s_date,
        ]
        if team_ids is not None:
            leave_conds.append(LeaveRequest.employee_id.in_(team_ids))
        leave_stmt = (
            select(LeaveRequest)
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .options(selectinload(LeaveRequest.employee))
            .where(and_(*leave_conds))
            .order_by(LeaveRequest.start_date.asc())
        )
        leaves = (await db.execute(leave_stmt)).scalars().all()
        for lv in leaves:
            emp = lv.employee
            team_leaves.append({
                "id": str(lv.id),
                "employee_id": str(lv.employee_id),
                "employee_name": f"{emp.first_name} {emp.last_name}".strip() if emp else "Unknown Employee",
                "leave_type": lv.leave_type,
                "start_date": lv.start_date.isoformat(),
                "end_date": lv.end_date.isoformat(),
                "total_days": float(lv.total_days),
                "status": lv.status,
            })

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Manager calendar retrieved successfully.",
        data={
            "start_date": s_date.isoformat(),
            "end_date": e_date.isoformat(),
            "events": [e.model_dump(mode="json") if hasattr(e, "model_dump") else e for e in events],
            "holidays": [h.model_dump(mode="json") if hasattr(h, "model_dump") else h for h in holidays],
            "team_leaves": team_leaves,
        },
    )


# ── Manager Timesheets ──────────────────────────────────────────────────────

def _serialize_manager_timesheet(ts: Timesheet) -> Dict[str, Any]:
    emp = ts.employee
    emp_name = f"{emp.first_name} {emp.last_name}".strip() if emp else "Unknown Employee"
    total_hours = sum(
        float(
            (e.monday_hours or 0)
            + (e.tuesday_hours or 0)
            + (e.wednesday_hours or 0)
            + (e.thursday_hours or 0)
            + (e.friday_hours or 0)
            + (e.saturday_hours or 0)
            + (e.sunday_hours or 0)
        )
        for e in (ts.entries or [])
    )
    payload = TimesheetResponse.model_validate(ts).model_dump(mode="json")
    payload.update({
        "employee_name": emp_name,
        "employee_code": emp.employee_id if emp else None,
        "department": emp.department if emp else None,
        "total_hours": round(total_hours, 2),
    })
    return payload


@router.get(
    "/timesheets",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="List team timesheets for manager",
)
async def get_manager_timesheets(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    status_filter: Optional[str] = Query(None, alias="status"),
    employee_id: Optional[uuid.UUID] = Query(None),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    company_id = _resolve_company_id(claims)
    role = _require_manager_or_admin(claims)
    user_id = _user_uuid(claims)

    team_ids: Optional[set[uuid.UUID]] = None
    if role == RoleEnum.MANAGER.value:
        team_ids = await _resolve_manager_team_ids(db, company_id, user_id)
        if not team_ids:
            return APIResponse[Dict[str, Any]](
                success=True,
                message="Team timesheets retrieved.",
                data={"items": [], "total": 0, "page": page, "limit": limit},
                meta={"total": 0, "page": page, "limit": limit},
            )

    conds = [
        Employee.company_id == company_id,
        Employee.is_deleted == False,  # noqa: E712
    ]
    if team_ids is not None:
        conds.append(Timesheet.employee_id.in_(team_ids))
    if employee_id is not None:
        conds.append(Timesheet.employee_id == employee_id)
    if status_filter and status_filter.strip().lower() != "all":
        norm_status = status_filter.strip().upper()
        if norm_status == "SUBMITTED":
            norm_status = "PENDING"
        conds.append(func.upper(Timesheet.status) == norm_status)
    if start_date is not None:
        conds.append(Timesheet.week_start_date >= start_date)
    if end_date is not None:
        conds.append(Timesheet.week_start_date <= end_date)

    count_stmt = (
        select(func.count(Timesheet.id))
        .join(Employee, Timesheet.employee_id == Employee.id)
        .where(and_(*conds))
    )
    total = int((await db.execute(count_stmt)).scalar() or 0)

    stmt = (
        select(Timesheet)
        .join(Employee, Timesheet.employee_id == Employee.id)
        .options(selectinload(Timesheet.employee), selectinload(Timesheet.entries))
        .where(and_(*conds))
        .order_by(Timesheet.week_start_date.desc(), Timesheet.created_at.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    rows = (await db.execute(stmt)).scalars().all()
    items = [_serialize_manager_timesheet(ts) for ts in rows]

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Team timesheets retrieved.",
        data={"items": items, "total": total, "page": page, "limit": limit},
        meta={"total": total, "page": page, "limit": limit},
    )


async def _get_reviewer_employee_id(db: AsyncSession, company_id: uuid.UUID, user_id: uuid.UUID) -> uuid.UUID:
    emp_id = (
        await db.execute(
            select(Employee.id).where(
                Employee.user_id == user_id,
                Employee.company_id == company_id,
                Employee.is_deleted == False,  # noqa: E712
            )
        )
    ).scalar_one_or_none()
    return emp_id or user_id


@router.post(
    "/timesheets/{timesheet_id}/review",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Approve or reject a team timesheet",
)
async def review_manager_timesheet(
    timesheet_id: uuid.UUID,
    payload: TimesheetApprovalRequest,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    company_id = _resolve_company_id(claims)
    role = _require_manager_or_admin(claims)
    user_id = _user_uuid(claims)
    reviewer_emp_id = await _get_reviewer_employee_id(db, company_id, user_id)

    ts = await TimesheetService(db).review_timesheet(
        timesheet_id=timesheet_id,
        status=payload.status,
        approved_by_id=user_id,
        rejection_reason=payload.rejection_reason,
        company_id=company_id,
        reviewer_employee_id=reviewer_emp_id,
        reviewer_role=role,
    )
    return APIResponse[Dict[str, Any]](
        success=True,
        message=f"Timesheet successfully {payload.status.lower()}.",
        data={"id": str(ts.id), "status": ts.status},
    )


@router.post(
    "/timesheets/{timesheet_id}/approve",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Approve a team timesheet",
)
async def approve_manager_timesheet(
    timesheet_id: uuid.UUID,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    return await review_manager_timesheet(
        timesheet_id=timesheet_id,
        payload=TimesheetApprovalRequest(status="APPROVED"),
        claims=claims,
        db=db,
    )


@router.post(
    "/timesheets/{timesheet_id}/reject",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Reject a team timesheet",
)
async def reject_manager_timesheet(
    timesheet_id: uuid.UUID,
    body: Optional[Dict[str, Any]] = Body(None),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    reason = None
    if isinstance(body, dict):
        reason = body.get("rejection_reason") or body.get("reason") or body.get("note")
    if not reason:
        raise HTTPException(status_code=422, detail="Rejection reason is required.")
    return await review_manager_timesheet(
        timesheet_id=timesheet_id,
        payload=TimesheetApprovalRequest(status="REJECTED", rejection_reason=str(reason)),
        claims=claims,
        db=db,
    )


# ── Manager Performance & Hierarchy ─────────────────────────────────────────

async def _build_manager_performance_data(
    db: AsyncSession,
    company_id: uuid.UUID,
    user_id: uuid.UUID,
    role: str,
) -> Dict[str, Any]:
    employees = await _get_scoped_employees(db, company_id, user_id, role)
    emp_ids = [e.id for e in employees]
    if not emp_ids:
        return {
            "summary": {
                "team_size": 0,
                "team_average_rating": 0.0,
                "active_evaluations": 0,
                "completed_evaluations": 0,
                "goals_total": 0,
                "goals_achieved": 0,
                "trainings_total": 0,
                "trainings_completed": 0,
                "top_performer": None,
            },
            "members": [],
            "reviews": [],
            "goals": [],
            "trainings": [],
        }

    emp_map = {e.id: e for e in employees}

    reviews = list(
        (
            await db.execute(
                select(PerformanceReview)
                .where(PerformanceReview.employee_id.in_(emp_ids))
                .order_by(PerformanceReview.created_at.desc())
            )
        ).scalars().all()
    )
    goals = list(
        (
            await db.execute(
                select(EmployeePerformanceGoal)
                .where(EmployeePerformanceGoal.employee_id.in_(emp_ids))
                .order_by(EmployeePerformanceGoal.due_date.asc())
            )
        ).scalars().all()
    )
    trainings = list(
        (
            await db.execute(
                select(TrainingAssignment)
                .options(selectinload(TrainingAssignment.training))
                .where(TrainingAssignment.employee_id.in_(emp_ids))
                .order_by(TrainingAssignment.assigned_at.desc())
            )
        ).scalars().all()
    )

    reviews_by_emp: Dict[uuid.UUID, List[PerformanceReview]] = {}
    for rev in reviews:
        reviews_by_emp.setdefault(rev.employee_id, []).append(rev)

    goals_by_emp: Dict[uuid.UUID, List[EmployeePerformanceGoal]] = {}
    for g in goals:
        goals_by_emp.setdefault(g.employee_id, []).append(g)

    trainings_by_emp: Dict[uuid.UUID, List[TrainingAssignment]] = {}
    for tr in trainings:
        trainings_by_emp.setdefault(tr.employee_id, []).append(tr)

    ratings: List[float] = []
    active_evaluations = 0
    completed_evaluations = 0
    top_performer: Optional[str] = None
    top_score = -1.0

    serialized_reviews: List[Dict[str, Any]] = []
    for rev in reviews:
        emp = emp_map.get(rev.employee_id)
        emp_name = f"{emp.first_name} {emp.last_name}".strip() if emp else "Unknown Employee"
        score_val = rev.reviewer_rating if rev.reviewer_rating is not None else rev.self_rating
        score_num = float(score_val) if score_val is not None else None
        if score_num is not None:
            ratings.append(score_num)
            if score_num > top_score:
                top_score = score_num
                top_performer = emp_name
        st_upper = (rev.status or "").upper()
        if st_upper == "COMPLETED":
            completed_evaluations += 1
        elif st_upper in {"DRAFT", "SUBMITTED", "IN_PROGRESS", "PENDING"}:
            active_evaluations += 1

        serialized_reviews.append({
            "id": str(rev.id),
            "cycle_id": str(rev.cycle_id),
            "employee_id": str(rev.employee_id),
            "employee_name": emp_name,
            "self_rating": float(rev.self_rating) if rev.self_rating is not None else None,
            "reviewer_rating": float(rev.reviewer_rating) if rev.reviewer_rating is not None else None,
            "ai_overall_score": float(rev.ai_overall_score) if rev.ai_overall_score is not None else None,
            "promotion_recommendation": bool(rev.promotion_recommendation),
            "status": rev.status,
            "created_at": rev.created_at.isoformat() if rev.created_at else None,
        })

    serialized_goals = []
    for g in goals:
        emp = emp_map.get(g.employee_id)
        emp_name = f"{emp.first_name} {emp.last_name}".strip() if emp else "Unknown Employee"
        serialized_goals.append({
            "id": str(g.id),
            "employee_id": str(g.employee_id),
            "employee_name": emp_name,
            "title": g.title,
            "description": g.description,
            "target_value": g.target_value,
            "current_value": g.current_value,
            "due_date": g.due_date.isoformat() if g.due_date else None,
            "status": g.status,
        })

    serialized_trainings = []
    for tr in trainings:
        emp = emp_map.get(tr.employee_id)
        emp_name = f"{emp.first_name} {emp.last_name}".strip() if emp else "Unknown Employee"
        serialized_trainings.append({
            "id": str(tr.id),
            "employee_id": str(tr.employee_id),
            "employee_name": emp_name,
            "training_id": str(tr.training_id),
            "course_title": tr.training.title if getattr(tr, "training", None) else None,
            "due_date": tr.due_date.isoformat() if tr.due_date else None,
            "priority": tr.priority,
            "status": tr.status,
            "progress": tr.progress,
        })

    members: List[Dict[str, Any]] = []
    for emp in employees:
        emp_revs = reviews_by_emp.get(emp.id, [])
        emp_goals = goals_by_emp.get(emp.id, [])
        emp_trains = trainings_by_emp.get(emp.id, [])
        latest_rev = emp_revs[0] if emp_revs else None
        latest_rating = None
        if latest_rev is not None:
            raw_r = latest_rev.reviewer_rating if latest_rev.reviewer_rating is not None else latest_rev.self_rating
            latest_rating = float(raw_r) if raw_r is not None else None
        members.append({
            "employee_id": str(emp.id),
            "employee_code": emp.employee_id,
            "name": f"{emp.first_name} {emp.last_name}".strip(),
            "department": emp.department,
            "designation": emp.designation,
            "latest_rating": latest_rating,
            "review_status": latest_rev.status if latest_rev else "NOT_STARTED",
            "goals_total": len(emp_goals),
            "goals_achieved": sum(1 for g in emp_goals if (g.status or "").upper() == "ACHIEVED"),
            "trainings_total": len(emp_trains),
            "trainings_completed": sum(1 for t in emp_trains if (t.status or "").lower() == "completed"),
        })

    team_avg = round(sum(ratings) / len(ratings), 2) if ratings else 0.0
    return {
        "summary": {
            "team_size": len(employees),
            "team_average_rating": team_avg,
            "active_evaluations": active_evaluations,
            "completed_evaluations": completed_evaluations,
            "goals_total": len(goals),
            "goals_achieved": sum(1 for g in goals if (g.status or "").upper() == "ACHIEVED"),
            "trainings_total": len(trainings),
            "trainings_completed": sum(1 for t in trainings if (t.status or "").lower() == "completed"),
            "top_performer": top_performer,
        },
        "members": members,
        "reviews": serialized_reviews,
        "goals": serialized_goals,
        "trainings": serialized_trainings,
    }


@router.get(
    "/performance",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Get manager team performance summary, reviews, goals, and training",
)
async def get_manager_performance(
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    company_id = _resolve_company_id(claims)
    role = _require_manager_or_admin(claims)
    user_id = _user_uuid(claims)
    data = await _build_manager_performance_data(db, company_id, user_id, role)
    return APIResponse[Dict[str, Any]](
        success=True,
        message="Manager team performance retrieved successfully.",
        data=data,
    )


@router.get(
    "/performance/export",
    summary="Export manager team performance as CSV",
)
async def export_manager_performance(
    export_format: str = Query("csv", alias="format", pattern="^(csv|excel|xlsx)$"),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> Response:
    import csv
    import io

    company_id = _resolve_company_id(claims)
    role = _require_manager_or_admin(claims)
    user_id = _user_uuid(claims)
    data = await _build_manager_performance_data(db, company_id, user_id, role)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Employee Code",
        "Employee Name",
        "Department",
        "Designation",
        "Latest Rating",
        "Review Status",
        "Goals Total",
        "Goals Achieved",
        "Trainings Total",
        "Trainings Completed",
    ])
    for m in data["members"]:
        writer.writerow([
            m.get("employee_code") or "",
            m.get("name") or "",
            m.get("department") or "",
            m.get("designation") or "",
            m.get("latest_rating") if m.get("latest_rating") is not None else "",
            m.get("review_status") or "",
            m.get("goals_total", 0),
            m.get("goals_achieved", 0),
            m.get("trainings_total", 0),
            m.get("trainings_completed", 0),
        ])

    filename = f"manager_team_performance_{date.today().isoformat()}.csv"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "text/csv; charset=utf-8",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    "/hierarchy",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Get manager team reporting hierarchy",
)
async def get_manager_hierarchy(
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    company_id = _resolve_company_id(claims)
    role = _require_manager_or_admin(claims)
    user_id = _user_uuid(claims)

    mgr_emp = (
        await db.execute(
            select(Employee).where(
                Employee.user_id == user_id,
                Employee.company_id == company_id,
                Employee.is_deleted == False,  # noqa: E712
            )
        )
    ).scalar_one_or_none()

    employees = await _get_scoped_employees(db, company_id, user_id, role)
    nodes = [
        {
            "id": str(e.id),
            "employee_id": e.employee_id,
            "name": f"{e.first_name} {e.last_name}".strip(),
            "department": e.department,
            "designation": e.designation,
            "email": e.company_email or e.personal_email,
            "status": e.status,
            "reporting_manager_id": str(e.reporting_manager_id) if e.reporting_manager_id else None,
            "manager_id": str(e.manager_id) if e.manager_id else None,
        }
        for e in employees
    ]

    root = None
    if mgr_emp is not None:
        root = {
            "id": str(mgr_emp.id),
            "employee_id": mgr_emp.employee_id,
            "name": f"{mgr_emp.first_name} {mgr_emp.last_name}".strip(),
            "department": mgr_emp.department,
            "designation": mgr_emp.designation,
            "email": mgr_emp.company_email or mgr_emp.personal_email,
            "status": mgr_emp.status,
            "direct_reports": nodes,
        }

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Manager team hierarchy retrieved successfully.",
        data={
            "root": root,
            "nodes": nodes,
            "total": len(nodes),
        },
    )
