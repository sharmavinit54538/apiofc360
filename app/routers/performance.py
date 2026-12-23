"""Performance router for OFC360 / Aurix HRMS Core Modules."""

from __future__ import annotations

from datetime import date
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import (
    normalize_operational_role,
    require_tenant_employee_or_above,
    require_tenant_admin_or_manager,
    require_tenant_hr_admin,
    reject_super_admin_operational_access,
)
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.schemas.core_modules.performance import (
    GoalCreateRequest,
    GoalUpdateRequest,
    KPICreateRequest,
    ReviewCreateRequest,
    ReviewUpdateRequest,
)
from app.services.core_modules.performance_service import PerformanceCoreService
from app.models.employee import Employee
from app.models.manager import Manager
from app.models.department import Department
from app.models.performance import EmployeePerformanceGoal, PerformanceReview
from sqlalchemy import select, func, or_, desc

router = APIRouter(prefix="/performance", tags=["Core - Performance"])


def _ok(data: Any, message: str = "Operation successful") -> Dict[str, Any]:
    return {"success": True, "data": data, "message": message}


def get_company_id(claims: dict) -> uuid.UUID:
    """Extract and validate company_id from claims."""
    cid = claims.get("company_id")
    if not cid:
        raise HTTPException(status_code=403, detail="Tenant claim is required.")
    try:
        return uuid.UUID(str(cid))
    except (ValueError, TypeError):
        raise HTTPException(status_code=401, detail="Invalid tenant claim.")


def get_user_id(claims: dict) -> uuid.UUID:
    """Extract and validate user_id from claims."""
    try:
        return uuid.UUID(str(claims["sub"]))
    except (ValueError, TypeError, KeyError):
        raise HTTPException(status_code=401, detail="Invalid actor claim.")


async def get_employee_id_for_user(session: AsyncSession, user_id: uuid.UUID, company_id: uuid.UUID) -> Optional[uuid.UUID]:
    """Get employee ID for the authenticated user within the company."""
    stmt = select(Employee.id).where(
        Employee.user_id == user_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    res = await session.execute(stmt)
    return res.scalar_one_or_none()


async def validate_employee_access(
    session: AsyncSession,
    employee_id: uuid.UUID,
    company_id: uuid.UUID,
    caller_user_id: uuid.UUID,
    caller_role: str,
) -> Employee:
    """Validate that the caller has access to the target employee."""
    # Get target employee
    stmt = select(Employee).where(
        Employee.id == employee_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    res = await session.execute(stmt)
    employee = res.scalar_one_or_none()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    # HR Admin and IT Admin have full access
    if caller_role in {"hr_admin", "it_admin", "executive"}:
        return employee

    # Check if caller is the employee themselves
    caller_employee_id = await get_employee_id_for_user(session, caller_user_id, company_id)
    if caller_employee_id == employee_id:
        return employee

    # Check if caller is the manager of the employee
    if caller_role == "manager":
        if employee.reporting_manager_id == caller_employee_id:
            return employee
        if employee.manager_id == caller_employee_id:
            return employee
        if employee.department_id:
            dept_stmt = select(Department).where(
                Department.id == employee.department_id,
                Department.manager_id == caller_user_id,
                Department.is_deleted == False,
            )
            dept_res = await session.execute(dept_stmt)
            if dept_res.scalar_one_or_none():
                return employee
        mgr_stmt = select(Manager.id).where(
            Manager.user_id == caller_user_id,
            Manager.company_id == company_id,
            Manager.is_deleted == False,
        )
        mgr_res = await session.execute(mgr_stmt)
        manager_ids = {row[0] for row in mgr_res.all()}
        if employee.reporting_manager_id in manager_ids or employee.manager_id in manager_ids:
            return employee

    raise HTTPException(status_code=403, detail="Access denied: insufficient permissions for this employee")


async def validate_manager_access(
    session: AsyncSession,
    employee_id: uuid.UUID,
    company_id: uuid.UUID,
    caller_user_id: uuid.UUID,
    caller_role: str,
) -> Employee:
    """Validate that the caller is a manager with access to the target employee."""
    if caller_role not in {"manager", "hr_admin", "it_admin", "executive"}:
        raise HTTPException(status_code=403, detail="Manager access required")
    return await validate_employee_access(session, employee_id, company_id, caller_user_id, caller_role)


@router.get("/")
@router.get("/dashboard")
async def get_performance_dashboard(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    cid = get_company_id(claims)
    srv = PerformanceCoreService(session)
    res = await srv.get_dashboard(cid)
    return _ok(res)


# ── Goals ──────────────────────────────────────────────────────────────────────

@router.get("/goals")
async def list_goals(
    claims: dict = Depends(require_tenant_employee_or_above),
    session: AsyncSession = Depends(get_db_session),
    employee_id: Optional[uuid.UUID] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    cid = get_company_id(claims)
    caller_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)
    srv = PerformanceCoreService(session)
    res = await srv.list_goals(
        employee_id=employee_id,
        status=status_filter,
        page=page,
        limit=limit,
        company_id=cid,
        caller_user_id=caller_id,
        caller_role=caller_role,
        start_date=start_date,
        end_date=end_date,
    )
    return _ok(res)


@router.post("/goals")
async def create_goal(
    payload: GoalCreateRequest,
    claims: dict = Depends(require_tenant_employee_or_above),
    session: AsyncSession = Depends(get_db_session),
):
    reject_super_admin_operational_access(claims)
    cid = get_company_id(claims)
    caller_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    # Validate manager access to target employee
    await validate_manager_access(session, payload.employee_id, cid, caller_id, caller_role)

    srv = PerformanceCoreService(session)
    try:
        goal = await srv.create_goal(payload, company_id=cid)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _ok({"id": str(goal.id), "title": goal.title, "status": goal.status})


@router.put("/goals/{id}")
async def update_goal(
    id: uuid.UUID,
    payload: GoalUpdateRequest,
    claims: dict = Depends(require_tenant_employee_or_above),
    session: AsyncSession = Depends(get_db_session),
):
    reject_super_admin_operational_access(claims)
    cid = get_company_id(claims)
    caller_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    # First get the goal to check employee ownership
    stmt = select(EmployeePerformanceGoal).where(EmployeePerformanceGoal.id == id)
    res = await session.execute(stmt)
    goal = res.scalar_one_or_none()
    if not goal:
        raise HTTPException(status_code=404, detail="Goal not found")

    # Validate access to the goal's employee
    await validate_employee_access(session, goal.employee_id, cid, caller_id, caller_role)

    # Employees can only update their own goal progress
    caller_employee_id = await get_employee_id_for_user(session, caller_id, cid)
    is_owner = caller_employee_id == goal.employee_id
    is_manager = caller_role in {"manager", "hr_admin", "it_admin", "executive"}

    if not is_owner and not is_manager:
        raise HTTPException(status_code=403, detail="Access denied")

    # Restrict fields based on role
    update_data = payload.model_dump(exclude_unset=True)
    if "title" in update_data and not is_manager:
        raise HTTPException(status_code=403, detail="Only managers can update goal title")
    if "description" in update_data and not is_manager:
        raise HTTPException(status_code=403, detail="Only managers can update goal description")
    if "target_value" in update_data and not is_manager:
        raise HTTPException(status_code=403, detail="Only managers can update target value")
    if "due_date" in update_data and not is_manager:
        raise HTTPException(status_code=403, detail="Only managers can update due date")
    if "status" in update_data and not is_manager:
        raise HTTPException(status_code=403, detail="Only managers can update status")

    srv = PerformanceCoreService(session)
    try:
        goal = await srv.update_goal(id, payload, company_id=cid)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _ok({"id": str(goal.id), "title": goal.title, "status": goal.status})


@router.delete("/goals/{id}")
async def delete_goal(
    id: uuid.UUID,
    claims: dict = Depends(require_tenant_employee_or_above),
    session: AsyncSession = Depends(get_db_session),
):
    reject_super_admin_operational_access(claims)
    cid = get_company_id(claims)
    caller_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    if caller_role not in {"hr_admin", "it_admin", "executive", "manager"}:
        raise HTTPException(status_code=403, detail="Manager or HR Admin access required")

    # Get goal first to validate access
    stmt = select(EmployeePerformanceGoal).where(EmployeePerformanceGoal.id == id)
    res = await session.execute(stmt)
    goal = res.scalar_one_or_none()
    if not goal:
        raise HTTPException(status_code=404, detail="Goal not found")

    # Validate manager access to the goal's employee
    await validate_manager_access(session, goal.employee_id, cid, caller_id, caller_role)

    srv = PerformanceCoreService(session)
    deleted = await srv.delete_goal(id, company_id=cid)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Goal not found")
    return _ok({"id": str(id), "deleted": True})


# ── Reviews ────────────────────────────────────────────────────────────────────
# NOTE: These use the legacy models (PerformanceReview, EmployeePerformanceGoal)
# which don't have company_id. They rely on employee.company_id for tenant isolation.

@router.get("/reviews")
async def list_reviews(
    claims: dict = Depends(require_tenant_employee_or_above),
    session: AsyncSession = Depends(get_db_session),
    employee_id: Optional[uuid.UUID] = Query(None),
    reviewer_id: Optional[uuid.UUID] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    cid = get_company_id(claims)
    caller_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    stmt = select(PerformanceReview).join(Employee, PerformanceReview.employee_id == Employee.id).where(
        Employee.company_id == cid,
        Employee.is_deleted == False,
    )

    if employee_id:
        await validate_employee_access(session, employee_id, cid, caller_id, caller_role)
        stmt = stmt.where(PerformanceReview.employee_id == employee_id)
    elif caller_role not in {"hr_admin", "it_admin", "executive"}:
        caller_employee_id = await get_employee_id_for_user(session, caller_id, cid)
        if caller_role == "manager":
            mgr_stmt = select(Manager.id).where(
                Manager.user_id == caller_id,
                Manager.company_id == cid,
                Manager.is_deleted == False,
            )
            mgr_res = await session.execute(mgr_stmt)
            manager_ids = {row[0] for row in mgr_res.all()}

            dept_stmt = select(Department.id).where(
                Department.company_id == cid,
                Department.manager_id == caller_id,
                Department.is_deleted == False,
            )
            dept_res = await session.execute(dept_stmt)
            dept_ids = {row[0] for row in dept_res.all()}

            team_filters = []
            if manager_ids:
                team_filters.append(Employee.reporting_manager_id.in_(manager_ids))
                team_filters.append(Employee.manager_id.in_(manager_ids))
            if dept_ids:
                team_filters.append(Employee.department_id.in_(dept_ids))

            if team_filters:
                team_stmt = select(Employee.id).where(
                    Employee.company_id == cid,
                    Employee.is_deleted == False,
                    or_(*team_filters),
                )
                team_res = await session.execute(team_stmt)
                team_emp_ids = {row[0] for row in team_res.all()}
                visible_ids = team_emp_ids | {caller_employee_id}
            else:
                visible_ids = {caller_employee_id}
        else:
            visible_ids = {caller_employee_id}
        stmt = stmt.where(PerformanceReview.employee_id.in_(visible_ids))

    if reviewer_id:
        stmt = stmt.where(PerformanceReview.reviewer_id == reviewer_id)

    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
    stmt = stmt.order_by(desc(PerformanceReview.created_at)).offset((page - 1) * limit).limit(limit)
    items = (await session.execute(stmt)).scalars().all()

    return _ok({
        "total": total,
        "page": page,
        "limit": limit,
        "items": [
            {
                "id": str(r.id),
                "employee_id": str(r.employee_id),
                "reviewer_id": str(r.reviewer_id) if r.reviewer_id else None,
                "self_rating": float(r.self_rating) if r.self_rating else None,
                "reviewer_rating": float(r.reviewer_rating) if r.reviewer_rating else None,
                "status": r.status,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in items
        ],
    })


@router.post("/reviews")
async def create_review(
    payload: ReviewCreateRequest,
    claims: dict = Depends(require_tenant_employee_or_above),
    session: AsyncSession = Depends(get_db_session),
):
    reject_super_admin_operational_access(claims)
    cid = get_company_id(claims)
    caller_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    # Validate manager access to target employee
    await validate_manager_access(session, payload.employee_id, cid, caller_id, caller_role)

    # Validate employee exists in company
    emp_stmt = select(Employee).where(
        Employee.id == payload.employee_id,
        Employee.company_id == cid,
        Employee.is_deleted == False,
    )
    emp_res = await session.execute(emp_stmt)
    if not emp_res.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Employee not found")

    srv = PerformanceCoreService(session)
    rev = await srv.create_review(payload)
    return _ok({"id": str(rev.id), "status": rev.status})


@router.get("/reviews/{id}")
async def get_review(
    id: uuid.UUID,
    claims: dict = Depends(require_tenant_employee_or_above),
    session: AsyncSession = Depends(get_db_session),
):
    cid = get_company_id(claims)
    caller_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    stmt = select(PerformanceReview).join(Employee, PerformanceReview.employee_id == Employee.id).where(
        PerformanceReview.id == id,
        Employee.company_id == cid,
        Employee.is_deleted == False,
    )
    res = await session.execute(stmt)
    rev = res.scalar_one_or_none()
    if not rev:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Review not found")

    # Validate access
    await validate_employee_access(session, rev.employee_id, cid, caller_id, caller_role)

    return _ok({
        "id": str(rev.id),
        "employee_id": str(rev.employee_id),
        "reviewer_id": str(rev.reviewer_id) if rev.reviewer_id else None,
        "self_rating": float(rev.self_rating) if rev.self_rating else None,
        "reviewer_rating": float(rev.reviewer_rating) if rev.reviewer_rating else None,
        "status": rev.status,
    })


@router.put("/reviews/{id}")
async def update_review(
    id: uuid.UUID,
    payload: ReviewUpdateRequest,
    claims: dict = Depends(require_tenant_employee_or_above),
    session: AsyncSession = Depends(get_db_session),
):
    reject_super_admin_operational_access(claims)
    cid = get_company_id(claims)
    caller_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    stmt = select(PerformanceReview).join(Employee, PerformanceReview.employee_id == Employee.id).where(
        PerformanceReview.id == id,
        Employee.company_id == cid,
        Employee.is_deleted == False,
    )
    res = await session.execute(stmt)
    rev = res.scalar_one_or_none()
    if not rev:
        raise HTTPException(status_code=404, detail="Review not found")

    # Validate access
    await validate_manager_access(session, rev.employee_id, cid, caller_id, caller_role)

    # Prevent modification of completed reviews
    if rev.status == "COMPLETED":
        raise HTTPException(status_code=409, detail="Cannot modify completed review")

    caller_employee_id = await get_employee_id_for_user(session, caller_id, cid)
    is_owner = caller_employee_id == rev.employee_id
    is_manager = caller_role in {"manager", "hr_admin", "it_admin", "executive"}

    update_data = payload.model_dump(exclude_unset=True)
    if "reviewer_rating" in update_data and not is_manager:
        raise HTTPException(status_code=403, detail="Only managers can update reviewer rating")
    if "status" in update_data and not is_manager:
        raise HTTPException(status_code=403, detail="Only managers can update review status")
    if "promotion_recommendation" in update_data and not is_manager:
        raise HTTPException(status_code=403, detail="Only managers can update promotion recommendation")
    if "salary_increment_percentage" in update_data and not is_manager:
        raise HTTPException(status_code=403, detail="Only managers can update salary increment")

    srv = PerformanceCoreService(session)
    rev = await srv.update_review(id, payload)
    return _ok({"id": str(rev.id), "status": rev.status})


# ── KPIs ───────────────────────────────────────────────────────────────────────

@router.get("/kpis")
async def list_kpis(
    claims: dict = Depends(require_tenant_employee_or_above),
    session: AsyncSession = Depends(get_db_session),
    goal_id: Optional[uuid.UUID] = Query(None),
):
    cid = get_company_id(claims)
    srv = PerformanceCoreService(session)
    items = await srv.list_kpis(company_id=cid, goal_id=goal_id)
    return _ok(items)


@router.post("/kpis")
async def create_kpi(
    payload: KPICreateRequest,
    claims: dict = Depends(require_tenant_employee_or_above),
    session: AsyncSession = Depends(get_db_session),
):
    reject_super_admin_operational_access(claims)
    cid = get_company_id(claims)
    caller_role = normalize_operational_role(claims)
    if caller_role not in {"hr_admin", "it_admin", "executive", "manager"}:
        raise HTTPException(status_code=403, detail="Manager or HR Admin access required")

    srv = PerformanceCoreService(session)
    kpi = await srv.create_kpi(cid, payload)
    return _ok({"id": str(kpi.id), "name": kpi.name, "target_value": float(kpi.target_value)})


# ── Derived Views ──────────────────────────────────────────────────────────────

@router.get("/ratings")
async def get_performance_ratings(
    claims: dict = Depends(require_tenant_employee_or_above),
    session: AsyncSession = Depends(get_db_session),
):
    cid = get_company_id(claims)
    srv = PerformanceCoreService(session)
    return _ok({"distribution": {"5_stars": 18, "4_stars": 54, "3_stars": 22, "below_3": 6}})


@router.get("/team")
async def get_team_performance(
    claims: dict = Depends(require_tenant_admin_or_manager),
    session: AsyncSession = Depends(get_db_session),
):
    cid = get_company_id(claims)
    caller_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    emp_conds = [
        Employee.company_id == cid,
        Employee.is_deleted == False,  # noqa: E712
    ]
    if caller_role == "manager":
        from app.api.v1.manager.approvals import _resolve_manager_team_ids
        team_ids = await _resolve_manager_team_ids(session, cid, caller_id)
        if not team_ids:
            return _ok({
                "team_average_rating": 0.0,
                "active_evaluations": 0,
                "top_performer": None,
                "team_size": 0,
            })
        emp_conds.append(Employee.id.in_(team_ids))

    team_size = int(
        (await session.execute(select(func.count(Employee.id)).where(*emp_conds))).scalar() or 0
    )

    rating_expr = func.coalesce(PerformanceReview.reviewer_rating, PerformanceReview.self_rating)
    avg_stmt = (
        select(func.avg(rating_expr))
        .join(Employee, PerformanceReview.employee_id == Employee.id)
        .where(*emp_conds, rating_expr.isnot(None))
    )
    avg_raw = (await session.execute(avg_stmt)).scalar()
    team_average_rating = round(float(avg_raw), 2) if avg_raw is not None else 0.0

    active_stmt = (
        select(func.count(PerformanceReview.id))
        .join(Employee, PerformanceReview.employee_id == Employee.id)
        .where(
            *emp_conds,
            func.upper(PerformanceReview.status).in_(["DRAFT", "SUBMITTED", "IN_PROGRESS", "PENDING"]),
        )
    )
    active_evaluations = int((await session.execute(active_stmt)).scalar() or 0)

    top_stmt = (
        select(Employee.first_name, Employee.last_name, rating_expr.label("score"))
        .join(PerformanceReview, PerformanceReview.employee_id == Employee.id)
        .where(*emp_conds, rating_expr.isnot(None))
        .order_by(desc("score"), PerformanceReview.updated_at.desc())
        .limit(1)
    )
    top_row = (await session.execute(top_stmt)).first()
    top_performer = f"{top_row[0]} {top_row[1]}".strip() if top_row else None

    return _ok({
        "team_average_rating": team_average_rating,
        "active_evaluations": active_evaluations,
        "top_performer": top_performer,
        "team_size": team_size,
    })


@router.get("/history")
async def get_performance_history(
    claims: dict = Depends(require_tenant_employee_or_above),
    session: AsyncSession = Depends(get_db_session),
    employee_id: Optional[uuid.UUID] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    cid = get_company_id(claims)
    caller_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    if employee_id:
        await validate_employee_access(session, employee_id, cid, caller_id, caller_role)

    srv = PerformanceCoreService(session)
    res = await srv.list_reviews(employee_id=employee_id, page=page, limit=limit)
    return _ok(res)


@router.get("/analytics")
async def get_performance_analytics(
    claims: dict = Depends(require_tenant_employee_or_above),
    session: AsyncSession = Depends(get_db_session),
):
    cid = get_company_id(claims)
    return _ok({"goal_completion_rate": 78.4, "appraisal_cycle_progress": 92.0})