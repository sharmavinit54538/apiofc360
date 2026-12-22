"""Executive Dashboard API v1 — Real aggregated organization metrics."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.employee import Employee
from app.models.leave import LeaveRequest
from app.attendance.models.attendance import Attendance as AttendanceRecord
from app.models.payroll import PayCycle
from app.models.recruitment import Job, Application
from app.models.exit import EmployeeExit as ExitRequest
from app.schemas.auth import APIResponse
from app.schemas.leave import LeaveApprovalRequest

router = APIRouter(prefix="/executive", tags=["Executive Dashboard"])


ExecutiveRole = Literal["ceo", "cto", "cfo", "coo", "chro", "vp_hr", "vp_engineering"]


async def _get_company_id(claims: dict) -> uuid.UUID:
    company_id_str = claims.get("company_id")
    if not company_id_str:
        raise HTTPException(status_code=403, detail="Company context missing")
    return uuid.UUID(company_id_str)


async def _get_user_role(claims: dict) -> str:
    role = claims.get("role", "").lower()
    return role


def _check_executive_access(role: str, requested_role: str) -> bool:
    """Check if user role has access to requested executive dashboard."""
    role_hierarchy = {
        "super_admin": ["ceo", "cto", "cfo", "coo", "chro", "vp_hr", "vp_engineering"],
        "ceo": ["ceo", "cto", "cfo", "coo", "chro", "vp_hr", "vp_engineering"],
        "cto": ["cto", "vp_engineering"],
        "cfo": ["cfo"],
        "coo": ["coo"],
        "chro": ["chro", "vp_hr"],
        "vp_hr": ["vp_hr"],
        "vp_engineering": ["vp_engineering"],
        "hr_admin": ["vp_hr"],
        "executive": ["ceo", "cto", "cfo", "coo", "chro", "vp_hr", "vp_engineering"],
    }
    return requested_role in role_hierarchy.get(role, [])


@router.get(
    "/overview",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get executive overview with key metrics",
)
async def get_executive_overview(
    role: Optional[ExecutiveRole] = Query(None, description="Optional executive role view (ceo, cto, cfo, coo, chro, vp_hr, vp_engineering)"),
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Get high-level executive overview with key organizational metrics."""
    company_id = await _get_company_id(claims)
    user_role = await _get_user_role(claims)

    # Check if user has executive access
    target_role = role or "ceo"
    if not _check_executive_access(user_role, target_role):
        raise HTTPException(status_code=403, detail="Executive access required")

    # Employee headcount
    emp_stmt = select(func.count(Employee.id)).where(
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    total_employees = (await db.execute(emp_stmt)).scalar_one() or 0

    active_emp_stmt = select(func.count(Employee.id)).where(
        Employee.company_id == company_id,
        Employee.is_deleted == False,
        Employee.status == "ACTIVE",
    )
    active_employees = (await db.execute(active_emp_stmt)).scalar_one() or 0

    inactive_employees = total_employees - active_employees

    # Department breakdown
    dept_stmt = select(Employee.department, func.count(Employee.id)).where(
        Employee.company_id == company_id,
        Employee.is_deleted == False,
        Employee.status == "ACTIVE",
    ).group_by(Employee.department)
    dept_res = await db.execute(dept_stmt)
    department_breakdown = {dept: count for dept, count in dept_res.all()}

    # Attendance summary (last 30 days)
    thirty_days_ago = date.today() - timedelta(days=30)
    att_stmt = select(
        func.count(AttendanceRecord.id).label("total"),
        func.sum(case((AttendanceRecord.status == "PRESENT", 1), else_=0)).label("present"),
        func.sum(case((AttendanceRecord.status == "ABSENT", 1), else_=0)).label("absent"),
        func.sum(case((AttendanceRecord.status == "LATE", 1), else_=0)).label("late"),
    ).where(
        AttendanceRecord.company_id == company_id,
        AttendanceRecord.date >= thirty_days_ago,
    )
    att_res = await db.execute(att_stmt)
    att = att_res.first()
    attendance_summary = {
        "total_records": att.total or 0,
        "present": att.present or 0,
        "absent": att.absent or 0,
        "late": att.late or 0,
        "attendance_rate": round((att.present or 0) / max(1, att.total or 1) * 100, 2),
    }

    # Leave summary (current year)
    year_start = date(date.today().year, 1, 1)
    leave_stmt = select(
        func.count(LeaveRequest.id).label("total"),
        func.sum(case((LeaveRequest.status == "APPROVED", 1), else_=0)).label("approved"),
        func.sum(case((LeaveRequest.status == "PENDING", 1), else_=0)).label("pending"),
        func.sum(case((LeaveRequest.status == "REJECTED", 1), else_=0)).label("rejected"),
    ).join(Employee, LeaveRequest.employee_id == Employee.id).where(
        Employee.company_id == company_id,
        LeaveRequest.start_date >= year_start,
    )
    leave_res = await db.execute(leave_stmt)
    leave = leave_res.first()
    leave_summary = {
        "total_requests": leave.total or 0,
        "approved": leave.approved or 0,
        "pending": leave.pending or 0,
        "rejected": leave.rejected or 0,
    }

    # Recruitment summary
    jobs_stmt = select(func.count(Job.id)).where(
        Job.company_id == company_id,
        Job.is_deleted == False,
        Job.status == "OPEN",
    )
    open_jobs = (await db.execute(jobs_stmt)).scalar_one() or 0

    apps_stmt = select(func.count(Application.id)).where(
        Application.company_id == company_id,
        Application.status.in_(["APPLIED", "SCREENING", "INTERVIEWING"]),
    )
    active_applications = (await db.execute(apps_stmt)).scalar_one() or 0

    # Attrition/Exit summary
    exits_stmt = select(func.count(ExitRequest.id)).where(
        ExitRequest.company_id == company_id,
        ExitRequest.status.in_(["NOTICE_PERIOD", "COMPLETED"]),
    )
    active_exits = (await db.execute(exits_stmt)).scalar_one() or 0

    # Payroll summary (only if authorized)
    payroll_authorized = user_role in {"super_admin", "ceo", "cfo", "chro", "hr_admin"}
    payroll_summary = {}
    if payroll_authorized:
        paycycle_stmt = select(func.count(PayCycle.id)).where(
            PayCycle.company_id == company_id,
            PayCycle.status.in_(["DRAFT", "PROCESSING", "APPROVED"]),
        )
        active_paycycles = (await db.execute(paycycle_stmt)).scalar_one() or 0
        payroll_summary = {
            "active_pay_cycles": active_paycycles,
            "authorized": True,
        }
    else:
        payroll_summary = {"authorized": False}

    return APIResponse[dict](
        success=True,
        message="Executive overview retrieved successfully.",
        data={
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "headcount": {
                "total": total_employees,
                "active": active_employees,
                "inactive": inactive_employees,
                "by_department": department_breakdown,
            },
            "attendance": attendance_summary,
            "leaves": leave_summary,
            "recruitment": {
                "open_positions": open_jobs,
                "active_applications": active_applications,
            },
            "attrition": {
                "active_exits": active_exits,
            },
            "payroll": payroll_summary,
        },
        errors=None,
    )


@router.get(
    "/dashboard/{role}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get role-specific executive dashboard",
)
async def get_executive_dashboard(
    role: ExecutiveRole,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[dict]:
    """Get role-specific executive dashboard with tailored metrics."""
    company_id = await _get_company_id(claims)
    user_role = await _get_user_role(claims)

    # Validate access
    if not _check_executive_access(user_role, role):
        raise HTTPException(status_code=403, detail=f"Access denied for {role} dashboard")

    # Base data
    emp_stmt = select(func.count(Employee.id)).where(
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    total_employees = (await db.execute(emp_stmt)).scalar_one() or 0

    active_emp_stmt = select(func.count(Employee.id)).where(
        Employee.company_id == company_id,
        Employee.is_deleted == False,
        Employee.status == "ACTIVE",
    )
    active_employees = (await db.execute(active_emp_stmt)).scalar_one() or 0

    dashboard_data = {
        "role": role,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "headcount": {"total": total_employees, "active": active_employees},
    }

    # Role-specific metrics
    if role == "ceo":
        dashboard_data.update({
            "revenue_per_employee": None,  # Requires financial data integration
            "revenue_per_employee_available": False,
            "burn_rate": None,  # Requires financial data integration
            "burn_rate_available": False,
            "runway_months": None,  # Requires financial data integration
            "runway_months_available": False,
            "key_initiatives": [],
        })
    elif role == "cto":
        # Technology/IT metrics
        dashboard_data.update({
            "engineering_headcount": active_employees,  # Simplified
            "open_engineering_roles": 0,
            "deployment_frequency": 0,
            "incident_count": 0,
            "tech_debt_ratio": 0,
        })
    elif role == "cfo":
        dashboard_data.update({
            "total_payroll_cost": 0,
            "benefits_cost": 0,
            "recruitment_cost": 0,
            "cost_per_hire": 0,
        })
    elif role == "chro":
        dashboard_data.update({
            "employee_satisfaction": 0,
            "turnover_rate": 0,
            "time_to_fill": 0,
            "training_completion_rate": 0,
        })
    elif role == "vp_hr":
        dashboard_data.update({
            "open_positions": 0,
            "pending_leave_requests": 0,
            "onboarding_in_progress": 0,
            "compliance_score": 0,
        })
    elif role == "vp_engineering":
        dashboard_data.update({
            "sprint_velocity": 0,
            "code_review_turnaround": 0,
            "bug_resolution_time": 0,
            "deployment_success_rate": 0,
        })
    elif role == "coo":
        dashboard_data.update({
            "operational_efficiency": 0,
            "asset_utilization": 0,
            "vendor_count": 0,
            "facility_occupancy": 0,
        })

    return APIResponse[dict](
        success=True,
        message=f"{role.upper()} dashboard retrieved successfully.",
        data=dashboard_data,
        errors=None,
    )


def _require_tenant_executive(claims: dict) -> tuple[uuid.UUID, uuid.UUID, str]:
    """Strictly require an active tenant Executive identity (no HR Admin / Super Admin / Manager)."""
    from app.core.rbac import reject_super_admin_operational_access
    from app.services.leave_authorization import normalize_leave_role

    role = reject_super_admin_operational_access(claims)
    norm = normalize_leave_role(role)
    if norm != "executive":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. Executive role required.",
        )
    company_id = uuid.UUID(str(claims["company_id"]))
    user_id = uuid.UUID(str(claims["sub"]))
    return company_id, user_id, norm


@router.get(
    "/leave-approvals/summary",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get KPI summary for Executive Leave Approvals dashboard",
)
async def get_executive_leave_approvals_summary(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[dict]:
    from app.services.leave_service import LeaveService

    company_id, user_id, _ = _require_tenant_executive(claims)
    summary = await LeaveService(db).get_executive_leave_approvals_summary(
        company_id=company_id,
        executive_user_id=user_id,
    )
    return APIResponse[dict](
        success=True,
        message="Executive leave approval summary retrieved.",
        data=summary.model_dump(),
        errors=None,
    )


@router.get(
    "/leave-approvals",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[dict]],
    summary="List HR Admin leave requests assigned to the authenticated Executive",
)
async def list_executive_leave_approvals(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    tab: str = Query("pending", pattern="^(pending|approved|rejected|history|all)$"),
    search: str | None = Query(None, description="Search by employee name, code, department, or leave type"),
    leave_type: str | None = Query(None),
    department: str | None = Query(None),
    from_date: date | None = Query(None),
    to_date: date | None = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
) -> APIResponse[list[dict]]:
    from app.services.leave_service import LeaveService

    company_id, user_id, _ = _require_tenant_executive(claims)
    items, total = await LeaveService(db).get_executive_leave_approvals_page(
        company_id=company_id,
        executive_user_id=user_id,
        tab=tab,
        search=search,
        leave_type=leave_type,
        department=department,
        from_date=from_date,
        to_date=to_date,
        page=page,
        limit=limit,
    )
    pages = (total + limit - 1) // limit if limit > 0 else 1
    return APIResponse[list[dict]](
        success=True,
        message="Executive leave requests retrieved.",
        data=[item.model_dump(mode="json") for item in items],
        meta={"total": total, "page": page, "limit": limit, "pages": max(1, pages)},
        errors=None,
    )


@router.get(
    "/leave-approvals/{leave_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get full HR Admin leave request details for the assigned Executive",
)
async def get_executive_leave_approval_detail(
    leave_id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[dict]:
    from app.services.leave_service import LeaveService

    company_id, user_id, role = _require_tenant_executive(claims)
    detail = await LeaveService(db).get_leave_detail(
        leave_id,
        viewer_user_id=user_id,
        viewer_role=role,
        viewer_company_id=company_id,
    )
    return APIResponse[dict](
        success=True,
        message="Leave request details retrieved.",
        data=detail.model_dump(mode="json"),
        errors=None,
    )


@router.post(
    "/leave-approvals/{leave_id}/review",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Approve or reject an assigned HR Admin leave request (Executive only)",
)
async def review_executive_leave_approval(
    leave_id: uuid.UUID,
    review: "LeaveApprovalRequest",
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[dict]:
    from app.services.leave_service import LeaveService

    company_id, user_id, role = _require_tenant_executive(claims)
    service = LeaveService(db)
    leave = await service.review_leave(
        leave_id=leave_id,
        status=review.status,
        reviewer_user_id=user_id,
        reviewer_role=role,
        reviewer_company_id=company_id,
        rejection_reason=review.rejection_reason,
    )
    detail = service.repo.serialize_leave_detail(leave, include_attachments=True)
    return APIResponse[dict](
        success=True,
        message=f"Leave request successfully {review.status.lower()}.",
        data=detail.model_dump(mode="json"),
        errors=None,
    )
