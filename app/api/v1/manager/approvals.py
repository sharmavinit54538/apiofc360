"""Manager Approvals Center API routes (/api/v1/manager/approvals)."""

from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.attendance.services.roster_rbac import get_authorized_manager_employee_ids
from app.core.rbac import ADMIN_MANAGER_ROLES, RoleEnum
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.employee import Employee
from app.models.leave import LeaveRequest
from app.models.payroll import ReimbursementClaim
from app.models.shift import ShiftChangeRequest
from app.models.timesheet import Timesheet
from app.models.travel import TravelRequest
from app.schemas.auth import APIResponse

router = APIRouter(prefix="/manager/approvals", tags=["Manager Approvals Center"])


def _resolve_company_id(claims: dict) -> uuid.UUID:
    """Resolve caller's company UUID or reject with 403 (excludes Super Admin)."""
    role = str(claims.get("role") or "").strip().lower()
    if role == RoleEnum.SUPER_ADMIN.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admin cannot access tenant approval operations.",
        )
    cid_raw = claims.get("company_id")
    if not cid_raw:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is not associated with an active company context.",
        )
    try:
        return uuid.UUID(str(cid_raw))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid company association.",
        ) from exc


def _require_manager_or_admin(claims: dict) -> str:
    """Ensure caller has manager, HR admin, or executive role."""
    raw_role = str(claims.get("role") or "").strip().lower()
    normalized = RoleEnum.from_str(raw_role)
    if (
        raw_role in ADMIN_MANAGER_ROLES
        or normalized in {RoleEnum.MANAGER, RoleEnum.HR_ADMIN, RoleEnum.EXECUTIVE, RoleEnum.IT_ADMIN}
    ):
        return normalized.value if normalized else raw_role
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Access denied. Manager or Admin role required.",
    )


async def _resolve_manager_team_ids(
    db: AsyncSession,
    company_id: uuid.UUID,
    manager_user_id: uuid.UUID,
) -> set[uuid.UUID]:
    """Resolve all employee IDs in the manager's team (direct, reporting_manager_id, manager_id, dept/branch)."""
    team_ids: set[uuid.UUID] = set()
    authorized = await get_authorized_manager_employee_ids(db, company_id, manager_user_id)
    if authorized:
        team_ids.update(authorized)

    mgr_emp_id = (
        await db.execute(
            select(Employee.id).where(
                Employee.user_id == manager_user_id,
                Employee.company_id == company_id,
                Employee.is_deleted == False,  # noqa: E712
            )
        )
    ).scalar_one_or_none()

    if mgr_emp_id is not None:
        direct_ids = (
            await db.execute(
                select(Employee.id).where(
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,  # noqa: E712
                    or_(
                        Employee.reporting_manager_id == mgr_emp_id,
                        Employee.manager_id == mgr_emp_id,
                    ),
                )
            )
        ).scalars().all()
        team_ids.update(direct_ids)
        team_ids.discard(mgr_emp_id)

    return team_ids


@router.get(
    "/pending",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Dict[str, Any]],
    summary="Get pending team approval requests (travel, leave, expense) for Manager Approvals Center",
)
async def get_pending_manager_approvals(
    request_type: Optional[str] = Query(None, alias="type", description="Filter by type: travel | leave | expense | all"),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[Dict[str, Any]]:
    company_id = _resolve_company_id(claims)
    role = _require_manager_or_admin(claims)
    user_id_raw = claims.get("sub")
    if not user_id_raw:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid user association.")
    user_id = uuid.UUID(str(user_id_raw))

    is_manager_only = role == RoleEnum.MANAGER.value
    team_ids: Optional[set[uuid.UUID]] = None
    if is_manager_only:
        team_ids = await _resolve_manager_team_ids(db, company_id, user_id)
        if not team_ids:
            return APIResponse[Dict[str, Any]](
                success=True,
                message="No pending approvals found for your team.",
                data={
                    "items": [],
                    "travel": [],
                    "leaves": [],
                    "expenses": [],
                    "shift_changes": [],
                    "timesheets": [],
                    "counts": {"total": 0, "travel": 0, "leaves": 0, "expenses": 0, "shift_changes": 0, "timesheets": 0},
                },
            )

    filter_type = (request_type or "all").strip().lower()
    include_travel = filter_type in ("all", "", "travel")
    include_leaves = filter_type in ("all", "", "leave", "leaves")
    include_expenses = filter_type in ("all", "", "expense", "expenses")
    include_shift_changes = filter_type in ("all", "", "shift", "shifts", "shift_change", "shift_changes")
    include_timesheets = filter_type in ("all", "", "timesheet", "timesheets")

    travel_items: List[Dict[str, Any]] = []
    leave_items: List[Dict[str, Any]] = []
    expense_items: List[Dict[str, Any]] = []
    shift_change_items: List[Dict[str, Any]] = []
    timesheet_items: List[Dict[str, Any]] = []

    if include_travel:
        t_conds = [
            Employee.company_id == company_id,
            Employee.is_deleted == False,  # noqa: E712
            TravelRequest.status == "manager-review",
        ]
        if team_ids is not None:
            t_conds.append(TravelRequest.employee_id.in_(team_ids))

        t_stmt = (
            select(TravelRequest)
            .join(Employee, TravelRequest.employee_id == Employee.id)
            .options(selectinload(TravelRequest.employee))
            .where(and_(*t_conds))
            .order_by(TravelRequest.created_at.desc())
        )
        travels = (await db.execute(t_stmt)).scalars().all()
        for t in travels:
            emp = t.employee
            emp_name = f"{emp.first_name} {emp.last_name}".strip() if emp else "Unknown Employee"
            travel_items.append({
                "id": str(t.id),
                "request_type": "travel",
                "category": "travel",
                "employee_id": str(t.employee_id),
                "employee_code": emp.employee_id if emp else None,
                "employee_name": emp_name,
                "department": emp.department if emp else None,
                "travel_type": t.type,
                "type": t.type,
                "purpose": t.purpose,
                "destination": t.destination,
                "travel_date": t.travel_date.isoformat(),
                "return_date": t.return_date.isoformat(),
                "budget": float(t.budget),
                "currency": t.currency,
                "hotel": t.hotel,
                "transportation": t.transportation,
                "status": t.status,
                "history": t.history,
                "created_at": t.created_at.isoformat(),
                "updated_at": t.updated_at.isoformat(),
            })

    if include_leaves:
        l_conds = [
            Employee.company_id == company_id,
            Employee.is_deleted == False,  # noqa: E712
            func.upper(LeaveRequest.status) == "PENDING",
        ]
        if team_ids is not None:
            l_conds.append(LeaveRequest.employee_id.in_(team_ids))

        l_stmt = (
            select(LeaveRequest)
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .options(selectinload(LeaveRequest.employee))
            .where(and_(*l_conds))
            .order_by(LeaveRequest.created_at.desc())
        )
        leaves = (await db.execute(l_stmt)).scalars().all()
        for lv in leaves:
            emp = lv.employee
            emp_name = f"{emp.first_name} {emp.last_name}".strip() if emp else "Unknown Employee"
            leave_items.append({
                "id": str(lv.id),
                "request_type": "leave",
                "category": "leave",
                "employee_id": str(lv.employee_id),
                "employee_code": emp.employee_id if emp else None,
                "employee_name": emp_name,
                "department": emp.department if emp else None,
                "leave_type": lv.leave_type,
                "start_date": lv.start_date.isoformat(),
                "end_date": lv.end_date.isoformat(),
                "total_days": float(lv.total_days),
                "reason": lv.reason,
                "status": lv.status,
                "created_at": lv.created_at.isoformat(),
                "updated_at": lv.updated_at.isoformat(),
            })

    if include_expenses:
        e_conds = [
            ReimbursementClaim.company_id == company_id,
            Employee.company_id == company_id,
            Employee.is_deleted == False,  # noqa: E712
            ReimbursementClaim.deleted_at.is_(None),
            func.upper(ReimbursementClaim.status) == "SUBMITTED",
        ]
        if team_ids is not None:
            e_conds.append(ReimbursementClaim.employee_id.in_(team_ids))

        e_stmt = (
            select(ReimbursementClaim)
            .join(Employee, ReimbursementClaim.employee_id == Employee.id)
            .options(selectinload(ReimbursementClaim.employee))
            .where(and_(*e_conds))
            .order_by(ReimbursementClaim.created_at.desc())
        )
        expenses = (await db.execute(e_stmt)).scalars().all()
        for exp in expenses:
            emp = exp.employee
            emp_name = f"{emp.first_name} {emp.last_name}".strip() if emp else "Unknown Employee"
            expense_items.append({
                "id": str(exp.id),
                "request_type": "expense",
                "category": exp.category,
                "expense_category": exp.category,
                "employee_id": str(exp.employee_id),
                "employee_code": emp.employee_id if emp else None,
                "employee_name": emp_name,
                "department": emp.department if emp else None,
                "amount": float(exp.amount),
                "currency": exp.currency,
                "expense_date": exp.claim_date.isoformat(),
                "description": exp.description,
                "merchant": exp.merchant,
                "receipt_url": exp.receipt_url,
                "status": exp.status.lower(),
                "created_at": exp.created_at.isoformat(),
                "updated_at": exp.updated_at.isoformat(),
            })

    if include_shift_changes:
        sc_conds = [
            ShiftChangeRequest.company_id == company_id,
            Employee.company_id == company_id,
            Employee.is_deleted == False,  # noqa: E712
            func.upper(ShiftChangeRequest.status) == "PENDING",
        ]
        if team_ids is not None:
            sc_conds.append(ShiftChangeRequest.employee_id.in_(team_ids))

        sc_stmt = (
            select(ShiftChangeRequest, Employee)
            .join(Employee, ShiftChangeRequest.employee_id == Employee.id)
            .where(and_(*sc_conds))
            .order_by(ShiftChangeRequest.created_at.desc())
        )
        shift_changes = (await db.execute(sc_stmt)).all()
        sc_shift_ids = {sc.requested_shift_id for sc, _ in shift_changes} | {
            sc.current_shift_id for sc, _ in shift_changes if sc.current_shift_id
        }
        sc_shifts_map: Dict[uuid.UUID, str] = {}
        if sc_shift_ids:
            from app.models.shift import Shift
            s_rows = (
                await db.execute(select(Shift.id, Shift.name).where(Shift.company_id == company_id, Shift.id.in_(sc_shift_ids)))
            ).all()
            sc_shifts_map = {r[0]: r[1] for r in s_rows}
        for sc, emp in shift_changes:
            emp_name = f"{emp.first_name} {emp.last_name}".strip() if emp else "Unknown Employee"
            shift_change_items.append({
                "id": str(sc.id),
                "request_type": "shift_change",
                "category": "shift_change",
                "employee_id": str(sc.employee_id),
                "employee_code": emp.employee_id if emp else None,
                "employee_name": emp_name,
                "department": emp.department if emp else None,
                "current_shift_id": str(sc.current_shift_id) if sc.current_shift_id else None,
                "current_shift_name": sc_shifts_map.get(sc.current_shift_id) if sc.current_shift_id else None,
                "requested_shift_id": str(sc.requested_shift_id),
                "requested_shift_name": sc_shifts_map.get(sc.requested_shift_id),
                "effective_date": sc.effective_date.isoformat(),
                "end_date": sc.end_date.isoformat() if sc.end_date else None,
                "reason": sc.reason,
                "status": sc.status,
                "created_at": sc.created_at.isoformat(),
                "updated_at": sc.updated_at.isoformat(),
            })

    if include_timesheets:
        ts_conds = [
            Employee.company_id == company_id,
            Employee.is_deleted == False,  # noqa: E712
            func.upper(Timesheet.status).in_(["PENDING", "SUBMITTED"]),
        ]
        if team_ids is not None:
            ts_conds.append(Timesheet.employee_id.in_(team_ids))

        ts_stmt = (
            select(Timesheet)
            .join(Employee, Timesheet.employee_id == Employee.id)
            .options(selectinload(Timesheet.employee), selectinload(Timesheet.entries))
            .where(and_(*ts_conds))
            .order_by(Timesheet.week_start_date.desc(), Timesheet.created_at.desc())
        )
        timesheets = (await db.execute(ts_stmt)).scalars().all()
        for ts in timesheets:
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
            timesheet_items.append({
                "id": str(ts.id),
                "request_type": "timesheet",
                "category": "timesheet",
                "employee_id": str(ts.employee_id),
                "employee_code": emp.employee_id if emp else None,
                "employee_name": emp_name,
                "department": emp.department if emp else None,
                "week_start_date": ts.week_start_date.isoformat(),
                "total_hours": round(total_hours, 2),
                "status": ts.status,
                "submitted_at": ts.submitted_at.isoformat() if ts.submitted_at else None,
                "created_at": ts.created_at.isoformat(),
                "updated_at": ts.updated_at.isoformat(),
            })

    unified_items = sorted(
        travel_items + leave_items + expense_items + shift_change_items + timesheet_items,
        key=lambda x: x["created_at"],
        reverse=True,
    )

    return APIResponse[Dict[str, Any]](
        success=True,
        message="Pending manager approvals retrieved successfully.",
        data={
            "items": unified_items,
            "travel": travel_items,
            "leaves": leave_items,
            "expenses": expense_items,
            "shift_changes": shift_change_items,
            "timesheets": timesheet_items,
            "counts": {
                "total": len(unified_items),
                "travel": len(travel_items),
                "leaves": len(leave_items),
                "expenses": len(expense_items),
                "shift_changes": len(shift_change_items),
                "timesheets": len(timesheet_items),
            },
        },
    )
