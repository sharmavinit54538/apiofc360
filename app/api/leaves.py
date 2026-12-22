"""API routes for Leave Management."""

import uuid
from datetime import date
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status

from app.core.exceptions import AppException, NotFoundException
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.repositories.leave_repository import LeaveRepository
from app.schemas.auth import APIResponse
from app.schemas.leave import (
    LeaveApprovalRequest,
    LeaveApproverContextResponse,
    LeaveBalanceDetailResponse,
    LeaveBalanceResponse,
    LeaveEmployeeItem,
    LeaveRequestCreate,
    LeaveRequestDetailResponse,
    LeaveRequestResponse,
)
from app.services.leave_authorization import (
    is_hr_admin_role,
    normalize_leave_role,
    resolve_assigned_executive_for_hr_admin,
    resolve_authoritative_role,
)
from app.services.leave_service import LeaveService, LEAVE_BACKDATE_DAYS

router = APIRouter(prefix="/leaves", tags=["Leave Management"])


def _resolve_company_id(claims: dict) -> uuid.UUID:
    """Resolve caller's company UUID or reject with 403 (excludes Super Admin)."""
    role = str(claims.get("role") or "").strip().lower()
    if role == "super_admin":
        raise AppException(
            message="Super Admin cannot access tenant leave or attendance operations.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    cid_raw = claims.get("company_id")
    if not cid_raw:
        raise AppException(
            message="Your account is not associated with an active company context.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    try:
        return uuid.UUID(str(cid_raw))
    except (ValueError, TypeError):
        raise AppException(
            message="Invalid company association.",
            status_code=status.HTTP_403_FORBIDDEN,
        )


async def _get_current_employee_id(claims: dict, db: Any) -> uuid.UUID:
    """Resolve current employee ID from logged-in user claims."""
    if str(claims.get("role") or "").strip().lower() == "super_admin":
        raise AppException(
            message="Super Admin cannot access tenant leave or attendance operations.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    user_id_raw = claims.get("sub")
    if not user_id_raw:
        raise AppException(message="Invalid user association.", status_code=status.HTTP_401_UNAUTHORIZED)

    user_id = uuid.UUID(str(user_id_raw))
    company_id = _resolve_company_id(claims)
    scope = await LeaveRepository(db).get_employee_scope_by_user_id(user_id)
    if not scope or scope[1] != company_id:
        raise AppException(message="Employee profile not found.", status_code=status.HTTP_404_NOT_FOUND)
    return scope[0]


@router.get(
    "/balances",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[LeaveBalanceResponse]],
    summary="Get current employee's leave balances",
)
async def get_balances(
    claims: dict = Depends(get_current_user_claims),
    db: Any = Depends(get_db_session),
) -> APIResponse[list[LeaveBalanceResponse]]:
    employee_id = await _get_current_employee_id(claims, db)
    service = LeaveService(db)
    balances = await service.get_leave_balances(employee_id)
    return APIResponse[list[LeaveBalanceResponse]](
        success=True,
        message="Leave balances retrieved.",
        data=balances,
    )


@router.get(
    "/balances/detailed",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[LeaveBalanceDetailResponse]],
    summary="Get current employee's comprehensive leave balances with all components",
)
async def get_detailed_balances(
    claims: dict = Depends(get_current_user_claims),
    db: Any = Depends(get_db_session),
) -> APIResponse[list[LeaveBalanceDetailResponse]]:
    employee_id = await _get_current_employee_id(claims, db)
    service = LeaveService(db)
    balances = await service.get_comprehensive_balances(employee_id)
    return APIResponse[list[LeaveBalanceDetailResponse]](
        success=True,
        message="Comprehensive leave balances retrieved.",
        data=balances,
    )


@router.post(
    "/apply",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[LeaveRequestDetailResponse],
    summary="Apply for leave",
)
async def apply_leave(
    body: LeaveRequestCreate,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    claims: dict = Depends(get_current_user_claims),
    db: Any = Depends(get_db_session),
) -> APIResponse[LeaveRequestDetailResponse]:
    employee_id = await _get_current_employee_id(claims, db)
    role = claims.get("role", "employee")
    service = LeaveService(db)
    leave = await service.apply_leave(employee_id, body, role=role, idempotency_key=idempotency_key)
    return APIResponse[LeaveRequestDetailResponse](
        success=True,
        message="Leave applied successfully.",
        data=service.repo.serialize_leave_detail(leave, include_attachments=True),
    )


@router.get(
    "/approver-context",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveApproverContextResponse],
    summary="Get current employee's leave approver context",
)
async def get_approver_context(
    claims: dict = Depends(get_current_user_claims),
    db: Any = Depends(get_db_session),
) -> APIResponse[LeaveApproverContextResponse]:
    employee_id = await _get_current_employee_id(claims, db)
    service = LeaveService(db)
    ctx = await service.get_approver_context(
        employee_id, fallback_role=claims.get("role")
    )
    return APIResponse[LeaveApproverContextResponse](
        success=True,
        message="Approver context retrieved.",
        data=ctx,
    )


@router.get(
    "/my",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[LeaveRequestDetailResponse]],
    summary="Get current employee's leave requests (alias for /history)",
)
@router.get(
    "/history",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[LeaveRequestDetailResponse]],
    summary="Get leave history for current employee",
)
async def get_history(
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(100, ge=1, le=100, description="Items per page"),
    claims: dict = Depends(get_current_user_claims),
    db: Any = Depends(get_db_session),
) -> APIResponse[list[LeaveRequestDetailResponse]]:
    employee_id = await _get_current_employee_id(claims, db)
    service = LeaveService(db)
    offset = (page - 1) * limit
    history, total = await service.get_employee_leaves_page(employee_id, limit=limit, offset=offset)
    return APIResponse[list[LeaveRequestDetailResponse]](
        success=True,
        message="Leave history retrieved.",
        data=history,
        meta={"total": total, "page": page, "limit": limit},
    )


@router.get(
    "/pending",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[LeaveRequestDetailResponse]],
    summary="Get all leaves pending approval",
)
async def get_pending(
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(100, ge=1, le=100, description="Items per page"),
    claims: dict = Depends(get_current_user_claims),
    db: Any = Depends(get_db_session),
) -> APIResponse[list[LeaveRequestDetailResponse]]:
    role = normalize_leave_role(claims.get("role"))
    if role not in ("hr_admin", "manager", "executive"):
        raise AppException(message="Access denied. Authorized reviewers only.", status_code=status.HTTP_403_FORBIDDEN)

    company_id = _resolve_company_id(claims)
    caller_user_id = uuid.UUID(str(claims["sub"]))

    service = LeaveService(db)
    pending, total = await service.get_pending_leaves_page(
        company_id=company_id, caller_user_id=caller_user_id, caller_role=role, limit=limit, offset=(page - 1) * limit
    )
    return APIResponse[list[LeaveRequestDetailResponse]](
        success=True,
        message="Pending leaves retrieved.",
        data=pending,
        meta={"total": total, "page": page, "limit": limit},
    )


@router.get(
    "/employees",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[LeaveEmployeeItem]],
    summary="List company employees (HR Admin only)",
)
async def get_company_employees(
    q: Optional[str] = Query(None, description="Search by name, employee code, department, or designation"),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
    claims: dict = Depends(get_current_user_claims),
    db: Any = Depends(get_db_session),
) -> APIResponse[list[LeaveEmployeeItem]]:
    role = normalize_leave_role(claims.get("role"))
    if role != "hr_admin":
        raise AppException(message="Access denied. HR Admins only.", status_code=status.HTTP_403_FORBIDDEN)

    company_id = _resolve_company_id(claims)
    service = LeaveService(db)
    employees = await service.get_company_employees(company_id=company_id, search=q, page=page, limit=limit)
    return APIResponse[list[LeaveEmployeeItem]](
        success=True,
        message="Company employees retrieved.",
        data=employees,
    )


@router.get(
    "/balances/{employee_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[LeaveBalanceResponse]],
    summary="Get leave balances for a specific employee (Admin/Manager only)",
)
async def get_employee_balances(
    employee_id: uuid.UUID,
    claims: dict = Depends(get_current_user_claims),
    db: Any = Depends(get_db_session),
) -> APIResponse[list[LeaveBalanceResponse]]:
    role = normalize_leave_role(claims.get("role"))
    if role not in ("hr_admin", "manager", "executive"):
        raise AppException(message="Access denied. Admin, Manager, or assigned Executive only.", status_code=status.HTTP_403_FORBIDDEN)

    company_id = _resolve_company_id(claims)
    service = LeaveService(db)

    # Tenant isolation: verify target employee belongs to caller's company
    target_emp = await service.repo.get_employee_by_id(employee_id)
    if not target_emp or target_emp.company_id != company_id:
        raise NotFoundException(message="Employee profile not found.")
    if role == "manager":
        manager_id = await service.repo.get_employee_id_by_user_id(uuid.UUID(str(claims["sub"])))
        if not manager_id or (
            target_emp.reporting_manager_id != manager_id
            and target_emp.manager_id != manager_id
        ):
            raise AppException(message="You can only view direct reports' balances.", status_code=403)
    elif role == "executive":
        target_role, _ = await resolve_authoritative_role(db, employee=target_emp)
        exec_id = await service.repo.get_employee_id_by_user_id(uuid.UUID(str(claims["sub"])))
        assigned_exec, _ = await resolve_assigned_executive_for_hr_admin(db, target_emp)
        if not is_hr_admin_role(target_role) or not exec_id or not assigned_exec or assigned_exec.id != exec_id:
            raise AppException(message="You can only view balances for your directly assigned HR Admins.", status_code=403)

    balances = await service.get_leave_balances(employee_id)
    return APIResponse[list[LeaveBalanceResponse]](
        success=True,
        message="Employee leave balances retrieved.",
        data=balances,
    )


# HR Admin: List all leave requests (must be registered before dynamic /{leave_id} routes)
@router.get(
    "/requests",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[LeaveRequestDetailResponse]],
    summary="List all leave requests (HR Admin/Manager)",
)
async def get_all_requests(
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
    status_filter: Optional[str] = Query(None, alias="status", description="Filter by status"),
    department: Optional[str] = Query(None, description="Filter by department"),
    employee_id: Optional[uuid.UUID] = Query(None, description="Filter by employee ID"),
    search: Optional[str] = Query(None, description="Search by name or employee code"),
    from_date: Optional[date] = Query(None, alias="from_date", description="Filter from date (overlap)"),
    to_date: Optional[date] = Query(None, alias="to_date", description="Filter to date (overlap)"),
    claims: dict = Depends(get_current_user_claims),
    db: Any = Depends(get_db_session),
) -> APIResponse[list[LeaveRequestDetailResponse]]:
    role = normalize_leave_role(claims.get("role"))
    if role not in ("hr_admin", "manager", "executive"):
        raise AppException(message="Access denied. Authorized reviewers only.", status_code=status.HTTP_403_FORBIDDEN)

    company_id = _resolve_company_id(claims)
    caller_user_id = uuid.UUID(str(claims["sub"]))

    service = LeaveService(db)
    manager_employee_id = None
    executive_employee_id = None
    executive_user_id = None
    exclude_hr_admin = False
    if role == "manager":
        manager_employee_id = await service.repo.get_employee_id_by_user_id(caller_user_id)
        if not manager_employee_id:
            raise AppException(message="Manager profile not found.", status_code=status.HTTP_404_NOT_FOUND)
        exclude_hr_admin = True
    elif role == "executive":
        executive_employee_id = await service.repo.get_employee_id_by_user_id(caller_user_id)
        if not executive_employee_id:
            return APIResponse[list[LeaveRequestDetailResponse]](
                success=True,
                message="Leave requests retrieved.",
                data=[],
                meta={"total": 0, "page": page, "limit": limit},
            )
        executive_user_id = caller_user_id
    items, total = await service.get_all_leave_requests(
        company_id=company_id,
        manager_employee_id=manager_employee_id,
        executive_employee_id=executive_employee_id,
        executive_user_id=executive_user_id,
        exclude_hr_admin=exclude_hr_admin,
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
        message="Leave requests retrieved.",
        data=[service.repo.serialize_leave_detail(l, include_attachments=True) for l in items],
        meta={"total": total, "page": page, "limit": limit},
    )


@router.get(
    "/{leave_id}/attachments/{attachment_id}/download",
    status_code=status.HTTP_200_OK,
    summary="Download an authorized leave supporting attachment",
)
async def download_leave_attachment(
    leave_id: uuid.UUID,
    attachment_id: uuid.UUID,
    claims: dict = Depends(get_current_user_claims),
    db: Any = Depends(get_db_session),
) -> Response:
    from app.services.leave_attachment_service import LeaveAttachmentService

    employee_id = await _get_current_employee_id(claims, db)
    role = normalize_leave_role(claims.get("role"))
    att_svc = LeaveAttachmentService(db)
    attachment = await att_svc.get_attachment(attachment_id, employee_id, role)
    if attachment.leave_request_id != leave_id:
        raise NotFoundException(message="Attachment not found.")
    content, filename, mime_type = await att_svc.download_attachment(attachment_id, employee_id, role)
    return Response(
        content=content,
        media_type=mime_type or "application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.get(
    "/{leave_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveRequestDetailResponse],
    summary="Get a single leave request with timeline and attachments",
)
async def get_leave_detail(
    leave_id: uuid.UUID,
    claims: dict = Depends(get_current_user_claims),
    db: Any = Depends(get_db_session),
) -> APIResponse[LeaveRequestDetailResponse]:
    company_id = _resolve_company_id(claims)
    user_id = uuid.UUID(str(claims["sub"]))
    role = normalize_leave_role(claims.get("role"))
    service = LeaveService(db)
    detail = await service.get_leave_detail(
        leave_id,
        viewer_user_id=user_id,
        viewer_role=role,
        viewer_company_id=company_id,
    )
    return APIResponse[LeaveRequestDetailResponse](
        success=True,
        message="Leave request details retrieved.",
        data=detail,
    )


@router.post(
    "/{leave_id}/review",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveRequestDetailResponse],
    summary="Approve or reject a leave request",
)
async def review_leave(
    leave_id: uuid.UUID,
    review: LeaveApprovalRequest,
    claims: dict = Depends(get_current_user_claims),
    db: Any = Depends(get_db_session),
) -> APIResponse[LeaveRequestDetailResponse]:
    role = normalize_leave_role(claims.get("role"))
    if role not in ("hr_admin", "manager", "executive"):
        raise AppException(message="Access denied. Authorized reviewers only.", status_code=status.HTTP_403_FORBIDDEN)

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
        data=service.repo.serialize_leave_detail(leave, include_attachments=True),
    )


@router.post(
    "/{leave_id}/cancel",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[LeaveRequestDetailResponse],
    summary="Cancel a leave request",
)
async def cancel_leave(
    leave_id: uuid.UUID,
    claims: dict = Depends(get_current_user_claims),
    db: Any = Depends(get_db_session),
) -> APIResponse[LeaveRequestDetailResponse]:
    company_id = _resolve_company_id(claims)
    user_id = uuid.UUID(str(claims["sub"]))
    role = claims.get("role", "employee").lower()

    service = LeaveService(db)
    leave = await service.cancel_leave(
        leave_id=leave_id,
        caller_user_id=user_id,
        caller_role=role,
        caller_company_id=company_id,
    )
    return APIResponse[LeaveRequestDetailResponse](
        success=True,
        message="Leave request cancelled successfully.",
        data=LeaveRequestDetailResponse.model_validate(leave),
    )
