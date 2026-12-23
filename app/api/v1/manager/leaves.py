"""Manager Leave Management API routes (/api/v1/manager/leaves)."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.schemas.auth import APIResponse
from app.schemas.leave import (
    LeaveApprovalRequest,
    LeaveBalanceResponse,
    LeaveRequestDetailResponse,
    LeaveRequestResponse,
)
from app.services.leave_service import LeaveService

router = APIRouter(prefix="/manager/leaves", tags=["Manager Leave Management"])


def _resolve_company_id(claims: dict) -> uuid.UUID:
    """Resolve caller's company UUID or reject with 403 (excludes Super Admin)."""
    role = str(claims.get("role") or "").strip().lower()
    if role == "super_admin":
        from app.core.exceptions import AppException
        raise AppException(
            message="Super Admin cannot access tenant leave or attendance operations.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    cid_raw = claims.get("company_id")
    if not cid_raw:
        from app.core.exceptions import AppException
        raise AppException(
            message="Your account is not associated with an active company context.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    try:
        return uuid.UUID(str(cid_raw))
    except (ValueError, TypeError):
        from app.core.exceptions import AppException
        raise AppException(
            message="Invalid company association.",
            status_code=status.HTTP_403_FORBIDDEN,
        )


async def _get_manager_team_scope(claims: dict, db: AsyncSession, company_id: uuid.UUID) -> set[uuid.UUID]:
    """Resolve manager's authorized team employee IDs using the same logic as /manager/approvals/pending."""
    role = str(claims.get("role") or "").strip().lower()
    if role != "manager":
        from app.core.exceptions import AppException
        raise AppException(
            message="Access denied. Manager role required.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    user_id_raw = claims.get("sub")
    if not user_id_raw:
        from app.core.exceptions import AppException
        raise AppException(message="Invalid user association.", status_code=status.HTTP_401_UNAUTHORIZED)
    from app.api.v1.manager.approvals import _resolve_manager_team_ids
    return await _resolve_manager_team_ids(db, company_id, uuid.UUID(str(user_id_raw)))


async def _get_manager_employee_id(claims: dict, db: AsyncSession) -> uuid.UUID:
    """Resolve current manager's employee ID from logged-in user claims."""
    role = str(claims.get("role") or "").strip().lower()
    if role != "manager":
        from app.core.exceptions import AppException
        raise AppException(
            message="Access denied. Manager role required.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    user_id_raw = claims.get("sub")
    if not user_id_raw:
        from app.core.exceptions import AppException
        raise AppException(message="Invalid user association.", status_code=status.HTTP_401_UNAUTHORIZED)

    user_id = uuid.UUID(str(user_id_raw))
    from app.repositories.leave_repository import LeaveRepository
    emp_id = await LeaveRepository(db).get_employee_id_by_user_id(user_id)
    if not emp_id:
        from app.core.exceptions import NotFoundException
        raise NotFoundException(message="Manager employee profile not found.")
    return emp_id


@router.get(
    "/requests",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[LeaveRequestDetailResponse]],
    summary="Get all leave requests for manager's team",
)
async def get_manager_team_requests(
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
    status_filter: Optional[str] = Query(None, alias="status", description="Filter by status"),
    department: Optional[str] = Query(None, description="Filter by department"),
    employee_id: Optional[uuid.UUID] = Query(None, description="Filter by employee ID"),
    search: Optional[str] = Query(None, description="Search by name or employee code"),
    from_date: Optional[date] = Query(None, alias="from_date", description="Filter from date (overlap)"),
    to_date: Optional[date] = Query(None, alias="to_date", description="Filter to date (overlap)"),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[list[LeaveRequestDetailResponse]]:
    company_id = _resolve_company_id(claims)
    team_ids = await _get_manager_team_scope(claims, db, company_id)

    service = LeaveService(db)
    items, total = await service.get_all_leave_requests(
        company_id=company_id,
        team_employee_ids=team_ids,
        exclude_hr_admin=True,
        status=status_filter,
        department=department,
        employee_id=employee_id,
        search=search,
        from_date=from_date,
        to_date=to_date,
        page=page,
        limit=limit,
    )

    return APIResponse[list[LeaveRequestDetailResponse]](
        success=True,
        message="Team leave requests retrieved.",
        data=[service.repo.serialize_leave_detail(l, include_attachments=True) for l in items],
        meta={"total": total, "page": page, "limit": limit},
    )


@router.get(
    "/calendar",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[LeaveRequestResponse]],
    summary="Get team leave calendar for manager",
)
async def get_manager_team_calendar(
    from_date: Optional[date] = Query(None, description="Start date for calendar view"),
    to_date: Optional[date] = Query(None, description="End date for calendar view"),
    start_date: Optional[date] = Query(None, description="Start date alias for calendar view"),
    end_date: Optional[date] = Query(None, description="End date alias for calendar view"),
    department: Optional[str] = Query(None, description="Filter by department"),
    employee_id: Optional[uuid.UUID] = Query(None, description="Filter by employee ID"),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[list[LeaveRequestResponse]]:
    today = date.today()
    eff_from = from_date or start_date or today.replace(day=1)
    if to_date or end_date:
        eff_to = to_date or end_date
    else:
        next_month = (eff_from.replace(day=28) + timedelta(days=4)).replace(day=1)
        eff_to = next_month - timedelta(days=1)

    if eff_from > eff_to:
        from app.core.exceptions import BadRequestException
        raise BadRequestException(message="from_date/start_date must be before or equal to to_date/end_date.")

    company_id = _resolve_company_id(claims)
    team_ids = await _get_manager_team_scope(claims, db, company_id)

    service = LeaveService(db)
    items, _ = await service.get_all_leave_requests(
        company_id=company_id,
        team_employee_ids=team_ids,
        exclude_hr_admin=True,
        department=department,
        employee_id=employee_id,
        from_date=eff_from,
        to_date=eff_to,
        status="APPROVED",
        page=1,
        limit=1000,
    )

    return APIResponse[list[LeaveRequestResponse]](
        success=True,
        message="Team leave calendar retrieved.",
        data=[LeaveRequestResponse.model_validate(l) for l in items],
    )


@router.get(
    "/history",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[LeaveRequestDetailResponse]],
    summary="Get team leave history for manager",
)
async def get_manager_team_history(
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(50, ge=1, le=100, description="Items per page"),
    status_filter: Optional[str] = Query(None, alias="status", description="Filter by status"),
    department: Optional[str] = Query(None, description="Filter by department"),
    employee_id: Optional[uuid.UUID] = Query(None, description="Filter by employee ID"),
    search: Optional[str] = Query(None, description="Search by name or employee code"),
    from_date: Optional[date] = Query(None, alias="from_date", description="Filter from date (overlap)"),
    to_date: Optional[date] = Query(None, alias="to_date", description="Filter to date (overlap)"),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[list[LeaveRequestDetailResponse]]:
    company_id = _resolve_company_id(claims)
    team_ids = await _get_manager_team_scope(claims, db, company_id)

    service = LeaveService(db)
    items, total = await service.get_all_leave_requests(
        company_id=company_id,
        team_employee_ids=team_ids,
        exclude_hr_admin=True,
        status=status_filter,
        department=department,
        employee_id=employee_id,
        search=search,
        from_date=from_date,
        to_date=to_date,
        page=page,
        limit=limit,
    )

    return APIResponse[list[LeaveRequestDetailResponse]](
        success=True,
        message="Team leave history retrieved.",
        data=[service.repo.serialize_leave_detail(l, include_attachments=True) for l in items],
        meta={"total": total, "page": page, "limit": limit},
    )


@router.get(
    "/balances/{employee_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[LeaveBalanceResponse]],
    summary="Get leave balances for a specific team member (Manager only)",
)
async def get_manager_team_member_balances(
    employee_id: uuid.UUID,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[list[LeaveBalanceResponse]]:
    company_id = _resolve_company_id(claims)
    team_ids = await _get_manager_team_scope(claims, db, company_id)

    service = LeaveService(db)

    # Verify target employee belongs to caller's company and is in the manager's team
    target_emp = await service.repo.get_employee_by_id(employee_id)
    if not target_emp or target_emp.company_id != company_id:
        from app.core.exceptions import NotFoundException
        raise NotFoundException(message="Employee profile not found.")

    if employee_id not in team_ids:
        from app.core.exceptions import AppException
        raise AppException(message="You can only view direct reports' balances.", status_code=403)

    balances = await service.get_leave_balances(employee_id)
    return APIResponse[list[LeaveBalanceResponse]](
        success=True,
        message="Team member leave balances retrieved.",
        data=balances,
    )


@router.post(
    "/{leave_id}/review",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveRequestDetailResponse],
    summary="Approve or reject a leave request (Manager)",
)
async def manager_review_leave(
    leave_id: uuid.UUID,
    review: LeaveApprovalRequest,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[LeaveRequestDetailResponse]:
    role = claims.get("role", "").lower()
    if role != "manager":
        from app.core.exceptions import AppException
        raise AppException(message="Access denied. Manager role required.", status_code=status.HTTP_403_FORBIDDEN)

    company_id = _resolve_company_id(claims)
    user_id = uuid.UUID(str(claims["sub"]))

    service = LeaveService(db)
    leave = await service.review_leave(
        leave_id=leave_id,
        status=review.status,
        reviewer_user_id=user_id,
        reviewer_role=role,
        reviewer_company_id=company_id,
        rejection_reason=review.rejection_reason,
    )
    return APIResponse[LeaveRequestDetailResponse](
        success=True,
        message=f"Leave request successfully {review.status.lower()}.",
        data=LeaveRequestDetailResponse.model_validate(leave),
    )


@router.get(
    "/export",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Export team leave data (Manager)",
)
async def export_manager_team_leaves(
    format: str = Query("csv", pattern="^(csv|excel)$", description="Export format"),
    status_filter: Optional[str] = Query(None, alias="status", description="Filter by status"),
    department: Optional[str] = Query(None, description="Filter by department"),
    employee_id: Optional[uuid.UUID] = Query(None, description="Filter by employee ID"),
    from_date: Optional[date] = Query(None, alias="from_date", description="Filter from date"),
    to_date: Optional[date] = Query(None, alias="to_date", description="Filter to date"),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[dict]:
    company_id = _resolve_company_id(claims)
    team_ids = await _get_manager_team_scope(claims, db, company_id)

    service = LeaveService(db)
    items, _ = await service.get_all_leave_requests(
        company_id=company_id,
        team_employee_ids=team_ids,
        exclude_hr_admin=True,
        status=status_filter,
        department=department,
        employee_id=employee_id,
        from_date=from_date,
        to_date=to_date,
        page=1,
        limit=10000,
    )

    # Build export data
    export_data = []
    for leave in items:
        export_data.append({
            "employee_name": leave.employee_name,
            "employee_code": leave.employee_code,
            "department": leave.department,
            "leave_type": leave.leave_type,
            "start_date": leave.start_date.isoformat() if leave.start_date else None,
            "end_date": leave.end_date.isoformat() if leave.end_date else None,
            "total_days": str(leave.total_days),
            "status": leave.status,
            "reason": leave.reason,
            "applied_at": leave.created_at.isoformat() if leave.created_at else None,
            "reviewed_at": leave.reviewed_at.isoformat() if leave.reviewed_at else None,
            "reviewed_by": leave.reviewed_by_name,
            "rejection_reason": leave.rejection_reason,
        })

    import csv
    import io
    from datetime import date, timedeltatime

    output = io.StringIO()
    if export_data:
        fieldnames = export_data[0].keys()
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(export_data)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"team_leave_export_{timestamp}.{format}"

    return APIResponse[dict](
        success=True,
        message="Export generated successfully.",
        data={
            "filename": filename,
            "format": format,
            "record_count": len(export_data),
            "content": output.getvalue() if format == "csv" else "Excel export not implemented in this version",
        },
    )
