"""Attendance router for OFC360 / Aurix HRMS Core Modules.

Note: Face biometric check-in/check-out endpoints have been moved to
/app/attendance/routers/ for real biometric verification with liveness detection.
This router provides non-biometric attendance operations only.
"""

import uuid
from datetime import date
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.permissions import _require_admin_or_manager, _uid
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.schemas.core_modules.attendance import (
    AttendanceCheckInRequest,
    AttendanceCheckOutRequest,
    AttendanceManualUpdateRequest,
    AttendanceRegularizationCreateRequest,
    AttendanceRegularizationActionRequest,
)
from app.services.core_modules.attendance_service import AttendanceCoreService
from app.attendance.services.access_scope import attendance_scope
from app.attendance.utils.timezone import company_today, get_company_tz

router = APIRouter(prefix="/attendance", tags=["Core - Attendance"])


def _ok(data: Any, message: str = "Operation successful") -> dict[str, Any]:
    return {"success": True, "data": data, "message": message}


def _get_cid(claims: dict) -> uuid.UUID:
    from app.core.rbac import reject_super_admin_operational_access
    reject_super_admin_operational_access(claims)
    cid = claims.get("company_id")
    return uuid.UUID(str(cid))


@router.get("/me")
async def get_my_attendance(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    cid = _get_cid(claims)
    uid = _uid(claims)
    srv = AttendanceCoreService(session)
    emp = await srv.get_employee_by_user_id(uid)
    if not emp or emp.company_id != cid:
        return _ok(None, "No employee record associated with current user")
    record = await srv.get_today_record(emp.id, company_today(await get_company_tz(session, str(cid))))
    return _ok(record)


@router.get("/status")
async def get_attendance_status(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    cid = _get_cid(claims)
    uid = _uid(claims)
    srv = AttendanceCoreService(session)
    emp = await srv.get_employee_by_user_id(uid)
    if not emp or emp.company_id != cid:
        return _ok({"status": "UNASSOCIATED", "checked_in": False})
    record = await srv.get_today_record(emp.id, company_today(await get_company_tz(session, str(cid))))
    checked_in = record is not None and record.check_in_time is not None
    checked_out = record is not None and record.check_out_time is not None
    return _ok({
        "employee_id": str(emp.id),
        "checked_in": checked_in,
        "checked_out": checked_out,
        "check_in_time": record.check_in_time.isoformat() if checked_in else None,
        "check_out_time": record.check_out_time.isoformat() if checked_out else None,
    })


@router.get("/today")
async def get_today_company_attendance(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    _require_admin_or_manager(claims)
    cid = _get_cid(claims)
    srv = AttendanceCoreService(session)
    scope = await attendance_scope(session, claims)
    res = await srv.list_records(company_id=cid, employee_ids=scope, from_date=company_today(await get_company_tz(session, str(cid))), to_date=company_today(await get_company_tz(session, str(cid))), page=page, limit=limit)
    return _ok(res)


@router.get("/history")
async def get_attendance_history(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    cid = _get_cid(claims)
    uid = _uid(claims)
    srv = AttendanceCoreService(session)
    emp = await srv.get_employee_by_user_id(uid)
    if not emp or emp.company_id != cid:
        return _ok({"total": 0, "page": page, "limit": limit, "items": []})
    res = await srv.list_records(company_id=cid, employee_id=emp.id, from_date=from_date, to_date=to_date, page=page, limit=limit)
    return _ok(res)


@router.get("/team")
async def get_team_attendance(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    _require_admin_or_manager(claims)
    cid = _get_cid(claims)
    srv = AttendanceCoreService(session)
    scope = await attendance_scope(session, claims)
    res = await srv.list_records(company_id=cid, employee_ids=scope, from_date=company_today(await get_company_tz(session, str(cid))), to_date=company_today(await get_company_tz(session, str(cid))), page=page, limit=limit)
    return _ok(res)


@router.get("/my-today")
async def get_my_today_attendance(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    """Get today's attendance record for the current employee (alias for /me)."""
    cid = _get_cid(claims)
    uid = _uid(claims)
    srv = AttendanceCoreService(session)
    emp = await srv.get_employee_by_user_id(uid)
    if not emp or emp.company_id != cid:
        return _ok(None, "No employee record associated with current user")
    record = await srv.get_today_record(emp.id, company_today(await get_company_tz(session, str(cid))))
    return _ok(record)


@router.get("/my-history")
async def get_my_attendance_history(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    """Get attendance history for the current employee (alias for /history)."""
    cid = _get_cid(claims)
    uid = _uid(claims)
    srv = AttendanceCoreService(session)
    emp = await srv.get_employee_by_user_id(uid)
    if not emp or emp.company_id != cid:
        return _ok({"total": 0, "page": page, "limit": limit, "items": []})
    res = await srv.list_records(company_id=cid, employee_id=emp.id, from_date=from_date, to_date=to_date, page=page, limit=limit)
    return _ok(res)


@router.get("/timeline")
async def get_my_attendance_timeline(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
):
    """Get attendance timeline/events for the current employee."""
    cid = _get_cid(claims)
    uid = _uid(claims)
    srv = AttendanceCoreService(session)
    emp = await srv.get_employee_by_user_id(uid)
    if not emp or emp.company_id != cid:
        return _ok({"items": [], "total": 0, "page": page, "limit": limit})
    res = await srv.list_records(company_id=cid, employee_id=emp.id, from_date=from_date, to_date=to_date, page=page, limit=limit)
    # Transform to timeline format
    timeline_items = []
    for item in res.get("items", []):
        timeline_items.append({
            "id": item.get("id"),
            "date": item.get("date"),
            "check_in_time": item.get("check_in_time"),
            "check_out_time": item.get("check_out_time"),
            "status": item.get("status"),
            "is_late": item.get("is_late"),
            "late_minutes": item.get("late_minutes"),
            "working_hours": item.get("working_hours"),
            "notes": item.get("notes"),
        })
    return _ok({
        "items": timeline_items,
        "total": res.get("total", 0),
        "page": page,
        "limit": limit,
    })


@router.get("/company")
async def get_company_attendance(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
):
    _require_admin_or_manager(claims)
    cid = _get_cid(claims)
    srv = AttendanceCoreService(session)
    scope = await attendance_scope(session, claims)
    res = await srv.list_records(company_id=cid, employee_ids=scope, page=page, limit=limit)
    return _ok(res)


@router.get("/records")
async def get_all_records(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    employee_id: str | None = Query(None),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    status: str | None = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    _require_admin_or_manager(claims)
    cid = _get_cid(claims)
    resolved_emp_id: uuid.UUID | None = None
    if employee_id:
        try:
            resolved_emp_id = uuid.UUID(str(employee_id))
        except ValueError:
            from sqlalchemy import select
            from app.models.employee import Employee
            resolved_emp_id = (
                await session.execute(
                    select(Employee.id).where(
                        Employee.employee_id == employee_id,
                        Employee.company_id == cid,
                        Employee.is_deleted == False,  # noqa: E712
                    )
                )
            ).scalar_one_or_none()
            if resolved_emp_id is None:
                return _ok({"total": 0, "page": page, "limit": limit, "items": [], "present_days": 0, "absent_days": 0, "late_days": 0})
    srv = AttendanceCoreService(session)
    scope = await attendance_scope(session, claims)
    res = await srv.list_records(company_id=cid, employee_ids=scope, employee_id=resolved_emp_id, from_date=from_date, to_date=to_date, status=status, page=page, limit=limit)
    if resolved_emp_id is not None:
        if scope is not None and resolved_emp_id not in scope:
            raise HTTPException(403, "Employee outside reporting scope")
        from app.attendance.models.attendance import Attendance
        from sqlalchemy import and_, case, func, or_, select
        summary_row = (
            await session.execute(
                select(
                    func.coalesce(func.sum(case((func.lower(Attendance.status).in_(("present", "late", "half_day", "half day", "wfh", "remote")), 1), else_=0)), 0).label("present_days"),
                    func.coalesce(func.sum(case((func.lower(Attendance.status) == "absent", 1), else_=0)), 0).label("absent_days"),
                    func.coalesce(func.sum(case((or_(Attendance.is_late.is_(True), func.lower(Attendance.status) == "late"), 1), else_=0)), 0).label("late_days"),
                ).where(and_(Attendance.employee_id == resolved_emp_id, Attendance.company_id == cid,
                                Attendance.date >= from_date if from_date else True,
                                Attendance.date <= to_date if to_date else True,
                                Attendance.status.ilike(status) if status else True))
            )
        ).one()
        present_d = int(summary_row.present_days or 0)
        late_d = int(summary_row.late_days or 0)
        res["present_days"] = present_d
        res["absent_days"] = int(summary_row.absent_days or 0)
        res["late_days"] = late_d
        if present_d > 0:
            res["punctuality"] = f"{round((max(0, present_d - late_d) / present_d) * 100, 1)}% on-time"
    return _ok(res)


@router.get("/analytics")
@router.get("/summary")
async def get_attendance_analytics(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    target_date: Optional[date] = Query(None),
):
    cid = _get_cid(claims)
    await attendance_scope(session, claims, organization_only=True)
    srv = AttendanceCoreService(session)
    res = await srv.get_analytics(company_id=cid, target_date=target_date)
    return _ok(res)


@router.get("/analytics/trends")
async def get_attendance_analytics_trends(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    start_date: Optional[date] = Query(None),
    startDate: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    endDate: Optional[date] = Query(None),
    view_mode: str | None = Query(None),
    viewMode: str | None = Query(None),
    department_id: str | None = Query(None),
    departmentId: str | None = Query(None),
    shift_id: str | None = Query(None),
    shiftId: str | None = Query(None),
    location_id: str | None = Query(None),
    locationId: str | None = Query(None),
):
    _require_admin_or_manager(claims)
    cid = _get_cid(claims)
    await attendance_scope(session, claims, organization_only=True)
    from app.attendance.services.analytics_service import AttendanceAnalyticsService
    data = await AttendanceAnalyticsService(session).get_attendance_trends(
        company_id=cid,
        start_date=start_date or startDate or from_date,
        end_date=end_date or endDate or to_date,
        view_mode=view_mode or viewMode or "week",
        department_id=department_id or departmentId,
        shift_id=shift_id or shiftId,
        location_id=location_id or locationId,
    )
    return _ok(data)


@router.get("/analytics/rate")
@router.get("/analytics/rate-kpi")
async def get_attendance_analytics_rate(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    start_date: Optional[date] = Query(None),
    startDate: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    endDate: Optional[date] = Query(None),
    view_mode: str | None = Query(None),
    viewMode: str | None = Query(None),
    department_id: str | None = Query(None),
    departmentId: str | None = Query(None),
    shift_id: str | None = Query(None),
    shiftId: str | None = Query(None),
    location_id: str | None = Query(None),
    locationId: str | None = Query(None),
):
    _require_admin_or_manager(claims)
    cid = _get_cid(claims)
    await attendance_scope(session, claims, organization_only=True)
    from app.attendance.services.analytics_service import AttendanceAnalyticsService
    data = await AttendanceAnalyticsService(session).get_attendance_rate(
        company_id=cid,
        start_date=start_date or startDate or from_date,
        end_date=end_date or endDate or to_date,
        view_mode=view_mode or viewMode or "week",
        department_id=department_id or departmentId,
        shift_id=shift_id or shiftId,
        location_id=location_id or locationId,
    )
    return _ok(data)


@router.get("/analytics/weekly")
async def get_attendance_analytics_weekly(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    weeks: int | None = Query(None, ge=1, le=12),
    start_date: Optional[date] = Query(None),
    startDate: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    endDate: Optional[date] = Query(None),
    view_mode: str | None = Query(None),
    viewMode: str | None = Query(None),
    department_id: str | None = Query(None),
    departmentId: str | None = Query(None),
    shift_id: str | None = Query(None),
    shiftId: str | None = Query(None),
    location_id: str | None = Query(None),
    locationId: str | None = Query(None),
):
    _require_admin_or_manager(claims)
    cid = _get_cid(claims)
    await attendance_scope(session, claims, organization_only=True)
    from app.attendance.services.analytics_service import AttendanceAnalyticsService
    resolved_start = start_date or startDate
    resolved_end = end_date or endDate
    if weeks is not None and not resolved_start and not resolved_end:
        from datetime import timedelta
        resolved_end = company_today(await get_company_tz(session, str(cid)))
        resolved_start = resolved_end - timedelta(weeks=weeks)
    data = await AttendanceAnalyticsService(session).get_attendance_weekly(
        company_id=cid,
        start_date=resolved_start,
        end_date=resolved_end,
        view_mode=view_mode or viewMode or "week",
        department_id=department_id or departmentId,
        shift_id=shift_id or shiftId,
        location_id=location_id or locationId,
    )
    return _ok(data)


@router.get("/calendar")
async def get_attendance_calendar(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    month: int = Query(9, ge=1, le=12),
    year: int = Query(2026, ge=2000, le=2100),
):
    cid = _get_cid(claims)
    if not cid:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Company context required")
    srv = AttendanceCoreService(session)
    cal = await srv.get_calendar(company_id=cid, month=month, year=year)
    return _ok(cal)


@router.get("/late")
async def get_late_records(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    cid = _get_cid(claims)
    srv = AttendanceCoreService(session)
    scope = await attendance_scope(session, claims)
    res = await srv.list_records(company_id=cid, employee_ids=scope, exception="late", page=page, limit=limit)
    return _ok(res)


@router.get("/early-leaving")
async def get_early_leaving_records(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    cid = _get_cid(claims)
    srv = AttendanceCoreService(session)
    scope = await attendance_scope(session, claims)
    res = await srv.list_records(company_id=cid, employee_ids=scope, exception="early", page=page, limit=limit)
    return _ok(res)


@router.get("/missing")
async def get_missing_punch_records(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    cid = _get_cid(claims)
    srv = AttendanceCoreService(session)
    scope = await attendance_scope(session, claims)
    res = await srv.list_records(company_id=cid, employee_ids=scope, exception="missing", page=page, limit=limit)
    return _ok(res)


@router.get("/overtime")
async def get_overtime_records(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    cid = _get_cid(claims)
    srv = AttendanceCoreService(session)
    scope = await attendance_scope(session, claims)
    res = await srv.list_records(company_id=cid, employee_ids=scope, exception="overtime", page=page, limit=limit)
    return _ok(res)


@router.get("/export")
async def export_attendance(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
):
    _require_admin_or_manager(claims)
    cid = _get_cid(claims)
    srv = AttendanceCoreService(session)
    scope = await attendance_scope(session, claims)
    res = await srv.list_records(company_id=cid, employee_ids=scope, from_date=from_date, to_date=to_date, page=1, limit=1000)
    
    # Generate CSV
    import csv
    import io
    from fastapi.responses import StreamingResponse
    
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Employee ID", "Date", "Check In", "Check Out", "Status", 
        "Is Late", "Late Minutes", "Working Hours", "Notes"
    ])
    page = 1
    while True:
        for item in res["items"]:
            writer.writerow([
                item["employee_id"],
                item["date"],
                item["check_in_time"] or "",
                item["check_out_time"] or "",
                item["status"],
                "Yes" if item["is_late"] else "No",
                item["late_minutes"],
                item["working_hours"],
                ("'" + item["notes"] if item["notes"] and item["notes"].lstrip().startswith(("=", "+", "-", "@")) else item["notes"] or ""),
            ])
    
        if len(res["items"]) < 1000:
            break
        page += 1
        res = await srv.list_records(company_id=cid, employee_ids=scope, from_date=from_date, to_date=to_date, page=page, limit=1000)

    output.seek(0)
    filename = f"attendance_export_{date.today().isoformat()}.csv"
    return StreamingResponse(
        io.BytesIO(output.getvalue().encode("utf-8")),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


@router.post("/check-in")
async def check_in(
    payload: AttendanceCheckInRequest,
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    uid = _uid(claims)
    cid = _get_cid(claims)
    srv = AttendanceCoreService(session)
    emp = await srv.get_employee_by_user_id(uid)
    if not emp or emp.company_id != cid:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee profile not found")
    record = await srv.check_in(emp.id, cid, payload)
    return _ok({"id": str(record.id), "status": record.status, "check_in_time": record.check_in_time.isoformat()})


@router.post("/check-out")
async def check_out(
    payload: AttendanceCheckOutRequest,
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    uid = _uid(claims)
    cid = _get_cid(claims)
    srv = AttendanceCoreService(session)
    emp = await srv.get_employee_by_user_id(uid)
    if not emp or emp.company_id != cid:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee profile not found")
    record = await srv.check_out(emp.id, cid, payload)
    return _ok({"id": str(record.id), "status": record.status, "check_out_time": record.check_out_time.isoformat() if record.check_out_time else None})


@router.put("/{attendance_id}")
@router.patch("/{attendance_id}")
async def update_attendance_record(
    attendance_id: uuid.UUID,
    payload: AttendanceManualUpdateRequest,
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    _require_admin_or_manager(claims)
    uid = _uid(claims)
    cid = _get_cid(claims)
    await attendance_scope(session, claims, organization_only=True)
    srv = AttendanceCoreService(session)
    from app.attendance.models.attendance import Attendance
    target = await session.get(Attendance, attendance_id)
    own = await srv.get_employee_by_user_id(uid)
    if target and own and target.employee_id == own.id:
        raise HTTPException(403, "Self-edit is not permitted")
    record = await srv.update_attendance(attendance_id, payload, editor_id=uid, requester_company_id=cid)
    return _ok({"id": str(record.id), "updated": True, "notes": record.notes})


@router.delete("/{attendance_id}")
async def delete_attendance_record(
    attendance_id: uuid.UUID,
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    _require_admin_or_manager(claims)
    cid = _get_cid(claims)
    await attendance_scope(session, claims, organization_only=True)
    srv = AttendanceCoreService(session)
    deleted = await srv.delete_attendance(attendance_id, requester_company_id=cid)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Record not found")
    return _ok({"id": str(attendance_id), "deleted": True})


@router.get("/regularization")
async def list_regularization_requests(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    _uid(claims)
    cid = _get_cid(claims)
    srv = AttendanceCoreService(session)
    res = await srv.list_regularizations(company_id=cid, employee_ids=await attendance_scope(session, claims), page=page, limit=limit)
    return _ok(res)


@router.post("/regularization")
async def create_regularization_request(
    payload: AttendanceRegularizationCreateRequest,
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    uid = _uid(claims)
    cid = _get_cid(claims)
    srv = AttendanceCoreService(session)
    emp = await srv.get_employee_by_user_id(uid)
    if not emp or emp.company_id != cid:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found")
    req = await srv.create_regularization(emp.id, cid, payload)
    return _ok({"id": str(req.id), "status": req.status, "message": "Regularization request submitted"})


@router.post("/regularization/{regularization_id}/review")
async def review_regularization_request(
    regularization_id: uuid.UUID,
    payload: AttendanceRegularizationActionRequest,
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    from app.core.rbac import normalize_operational_role
    cid = _get_cid(claims)
    decision = {"APPROVE": "APPROVED", "REJECT": "REJECTED"}.get(payload.action.upper(), payload.action.upper())
    req = await AttendanceCoreService(session).review_regularization(
        regularization_id, decision=decision, reviewer_id=_uid(claims),
        reviewer_role=normalize_operational_role(claims), reviewer_company_id=cid, remarks=payload.remarks,
    )
    return _ok({"id": str(req.id), "status": req.status})
