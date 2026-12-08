"""Reconcile approved half-day synthetic attendance with a real punch."""
from fastapi import HTTPException
from sqlalchemy import select
from app.attendance.models.attendance import Attendance
from app.models.leave import LeaveRequest

async def half_day_placeholder(db, employee_id, company_id, business_date):
    row = (await db.execute(select(Attendance).where(
        Attendance.employee_id == employee_id, Attendance.company_id == company_id,
        Attendance.date == business_date,
    ).with_for_update())).scalar_one_or_none()
    if not row:
        return None
    if row.punch_verified_by != "LEAVE_APPROVAL" or not row.leave_request_id or row.punch_type != "LEAVE":
        raise HTTPException(409, detail={"code": "ALREADY_CHECKED_IN"})
    leave = await db.get(LeaveRequest, row.leave_request_id)
    if not leave or leave.employee_id != employee_id or leave.status != "APPROVED" or not (leave.start_date <= business_date <= leave.end_date):
        raise HTTPException(409, "Leave record requires reconciliation")
    half = (leave.start_date == leave.end_date and leave.duration_type in {"HALF_DAY", "FIRST_HALF", "SECOND_HALF"}) or business_date.isoformat() in {str(d) for d in (leave.half_day_dates or [])}
    if not half:
        raise HTTPException(409, "Full-day approved leave blocks attendance")
    return row


def merge_half_day_punch(existing, new):
    if existing is None:
        return new
    # Leave remains authoritative in LeaveRequest, not a synthetic punch FK.
    for column in Attendance.__table__.columns:
        key = column.key
        if key not in {"id", "created_at", "updated_at", "leave_request_id"} and key in new.__dict__:
            setattr(existing, key, getattr(new, key))
    existing.leave_request_id = None
    existing.check_out_time = None
    existing.working_hours = 0.0
    existing.notes = new.notes
    return existing
