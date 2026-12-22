"""Exit Management API routes."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.core.rbac import normalize_operational_role, require_tenant_admin, require_tenant_hr_admin
from app.core.exceptions import AppException
from app.middleware.auth import get_current_user_claims
from app.schemas.auth import APIResponse
from app.schemas.exit import (
    AssetReturnCreate,
    AssetReturnResponse,
    ClearanceResponse,
    ClearanceUpdate,
    ExitDashboardStats,
    ExitDocumentResponse,
    ExitInitiationRequest,
    ExitInterviewCreate,
    ExitInterviewResponse,
    ExitListResponse,
    ExitResponse,
    FnfCreate,
    FnfPreviewResponse,
    FnfResponse,
    KTCreate,
    KTResponse,
    NoticePeriodAdjustmentRequest,
    ResignationRequest,
)
from app.services.exit_service import ExitService, get_exit_service

router = APIRouter(prefix="/exits", tags=["Exit Management"])

def _tenant_context(claims: dict, *, roles: set[str] | None = None, hide_platform: bool = False) -> tuple[uuid.UUID, uuid.UUID, str]:
    """Verified JWT context only. Normalize aliases consistently with tenant RBAC."""
    if not isinstance(claims, dict) or not claims.get("sub"):
        raise AppException(message="Authentication required.", status_code=401)
    role = normalize_operational_role(claims)
    if role == "super_admin":
        raise AppException(message="Exit request not found." if hide_platform else "Platform administrators cannot access tenant exit workflows.", status_code=404 if hide_platform else 403)
    if not role or (roles is not None and role not in roles):
        raise AppException(message="Access denied.", status_code=403)
    try:
        actor_id = uuid.UUID(str(claims["sub"]))
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise AppException(message="Invalid authenticated user identity.", status_code=401) from exc
    try:
        company_id = uuid.UUID(str(claims["company_id"]))
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise AppException(message="Valid organization context required.", status_code=403) from exc
    if not actor_id.int or not company_id.int:
        raise AppException(message="Invalid user or organization context.", status_code=403)
    return actor_id, company_id, role


async def _tenant_exit(service: ExitService, exit_id: uuid.UUID, company_id: uuid.UUID):
    """Scope the query itself; retain defensive ownership checks on the returned row."""
    exit_obj = await service.repo.get_exit_by_id(exit_id, company_id=company_id)
    if (not exit_obj or exit_obj.company_id != company_id or exit_obj.is_deleted):
        raise AppException(message="Exit request not found.", status_code=404)
    return exit_obj


async def _own_employee(service: ExitService, actor_id: uuid.UUID, company_id: uuid.UUID):
    employee = await service.employee_repo.get_by_user_id(actor_id)
    if (not employee or employee.company_id != company_id or employee.user_id != actor_id or employee.is_deleted):
        raise AppException(message="Access denied: valid employee profile required.", status_code=403)
    return employee


async def _direct_report(service: ExitService, exit_obj, actor_id: uuid.UUID, company_id: uuid.UUID):
    manager = await _own_employee(service, actor_id, company_id)
    target = await service.employee_repo.get_by_id(exit_obj.employee_id)
    if (not target or target.id != exit_obj.employee_id or target.company_id != company_id or target.is_deleted or target.id == manager.id or target.manager_id != manager.id):
        raise AppException(message="Access denied: not your direct report.", status_code=403)


async def _authorize_read(service: ExitService, exit_id: uuid.UUID, claims: dict):
    actor_id, company_id, role = _tenant_context(claims, hide_platform=True)
    exit_obj = await _tenant_exit(service, exit_id, company_id)
    if role in {"hr_admin", "it_admin", "executive", "finance_admin", "payroll_admin", "org_owner"}:
        return exit_obj
    if role == "manager":
        await _direct_report(service, exit_obj, actor_id, company_id)
    else:
        employee = await _own_employee(service, actor_id, company_id)
        if employee.id != exit_obj.employee_id:
            raise AppException(message="Access denied.", status_code=403)
    return exit_obj



# Helper dependency to enforce Manager, HR or Admin role
async def require_manager_or_hr_or_admin(claims: Annotated[dict, Depends(get_current_user_claims)]) -> dict:
    _, _, role = _tenant_context(claims)
    if role not in {"hr_admin", "manager"}:
        raise AppException(message="Access denied.", status_code=status.HTTP_403_FORBIDDEN)
    normalized_claims = dict(claims)
    normalized_claims["role"] = role
    return normalized_claims


async def require_exit_manager(claims: Annotated[dict, Depends(get_current_user_claims)]) -> dict:
    _, _, role = _tenant_context(claims)
    if role != "manager":
        raise AppException(message="Manager access required.", status_code=status.HTTP_403_FORBIDDEN)
    normalized_claims = dict(claims)
    normalized_claims["role"] = role
    return normalized_claims


# ---------------------------------------------------------------------------
# Employee Endpoints
# ---------------------------------------------------------------------------

@router.post(
    "/resign",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[ExitResponse],
    summary="Submit employee resignation",
)
async def submit_resignation(
    payload: ResignationRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[ExitResponse]:
    """Submit resignation request. Employee only. Enforces one active request rule."""
    user_id, company_id, _ = _tenant_context(claims)
    await _own_employee(service, user_id, company_id)
    res = await service.submit_resignation(user_id, payload)
    return APIResponse[ExitResponse](
        success=True,
        message="Resignation request submitted successfully.",
        data=res,
        errors=None,
    )


# ---------------------------------------------------------------------------
# HR-Initiated Exits
# ---------------------------------------------------------------------------

@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[ExitResponse],
    summary="HR initiates exit (termination, retirement, contract end, etc.)",
)
@router.post(
    "/hr-initiate",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[ExitResponse],
    summary="HR initiates exit (alias for POST /exits)",
)
async def hr_initiate_exit(
    payload: ExitInitiationRequest,
    claims: Annotated[dict, Depends(require_tenant_hr_admin)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[ExitResponse]:
    """HR/Admin initiates exit on behalf of employee.

    Supports: termination, retirement, contract_end, layoff, mutual_separation,
    probation_failure, medical_separation, death.

    Requires employee_id, last_working_date, exit_type, reason.
    For termination/layoff: effective_date recommended.
    For retirement/contract_end: effective_date mandatory.
    """
    actor_user_id, company_id, actor_role = _tenant_context(claims, roles={"hr_admin"})
    await _own_employee(service, actor_user_id, company_id)
    target = await service.employee_repo.get_by_id(payload.employee_id)
    if not target or target.company_id != company_id or target.is_deleted:
        raise AppException(message="Employee not found.", status_code=404)
    res = await service.hr_initiate_exit(payload, actor_user_id, actor_role)
    return APIResponse[ExitResponse](
        success=True,
        message=f"Exit initiated successfully (type: {payload.exit_type}).",
        data=res,
        errors=None,
    )

@router.get(
    "/me",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExitResponse],
    summary="Get currently logged in employee's resignation request (canonical alias for /my-request)",
)
@router.get(
    "/my-request",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExitResponse],
    summary="Get currently logged in employee's resignation request",
)
async def get_my_request(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[ExitResponse]:
    """Retrieve details of own resignation request."""
    user_id, company_id, _ = _tenant_context(claims)
    await _own_employee(service, user_id, company_id)
    res = await service.get_my_request(user_id)
    return APIResponse[ExitResponse](
        success=True,
        message="Resignation request details retrieved successfully.",
        data=res,
        errors=None,
    )

@router.delete(
    "/my-request",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Cancel own resignation request",
)
async def cancel_my_request(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[None]:
    """Cancel own active resignation request. Allowed only before HR/Notice period starts."""
    user_id, company_id, _ = _tenant_context(claims)
    await _own_employee(service, user_id, company_id)
    await service.cancel_my_request(user_id)
    return APIResponse[None](
        success=True,
        message="Resignation request cancelled successfully.",
        data=None,
        errors=None,
    )


@router.patch(
    "/{id}/withdraw",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Withdraw own resignation request by exit ID",
)
async def withdraw_my_request(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[None]:
    """Withdraw own active resignation request. Verifies ownership before cancelling."""
    user_id, company_id, _ = _tenant_context(claims)
    emp = await _own_employee(service, user_id, company_id)
    existing = await service.get_my_request(user_id)
    if not existing or existing.id != id or existing.employee_id != emp.id:
        raise AppException(message="Exit request not found.", status_code=404)
    await service.cancel_my_request(user_id)
    return APIResponse[None](
        success=True,
        message="Resignation request withdrawn successfully.",
        data=None,
        errors=None,
    )


# ---------------------------------------------------------------------------
# HR Operations
# ---------------------------------------------------------------------------

@router.get(
    "/stats",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExitDashboardStats],
    summary="Get exit dashboard statistics",
)
async def get_exit_stats(
    claims: Annotated[dict, Depends(require_tenant_hr_admin)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[ExitDashboardStats]:
    """Retrieve offboarding metrics counts. Admin and HR only with tenant scoping."""
    _, company_id, _ = _tenant_context(claims, roles={"hr_admin"})
    stats = await service.get_dashboard_stats(company_id)
    return APIResponse[ExitDashboardStats](
        success=True,
        message="Exit dashboard statistics retrieved successfully.",
        data=stats,
        errors=None,
    )

@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExitListResponse],
    summary="List exit requests (HR/Admin: tenant-wide; Employee: own record only)",
)
async def list_exits(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
    status_filter: str | None = Query(None, alias="status", description="Filter by exit status"),
    search: str | None = Query(None, description="Search by employee name or reason"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
) -> APIResponse[ExitListResponse]:
    """List exits. HR/Admin see all tenant exits; employees see only their own."""
    actor_id, company_id, role = _tenant_context(claims)
    if role in {"hr_admin", "it_admin", "executive", "finance_admin", "payroll_admin", "org_owner"}:
        result = await service.list_exits(
            status_filter=status_filter,
            search=search,
            page=page,
            limit=limit,
            company_id=company_id,
        )
    elif role == "manager":
        mgr_emp = await _own_employee(service, actor_id, company_id)
        rows = await service.repo.list_exits(
            status=status_filter,
            search=search,
            limit=limit,
            offset=(page - 1) * limit,
            company_id=company_id,
            manager_id=mgr_emp.id,
        )
        items = [
            {
                "id": str(r.id),
                "employee_id": str(r.employee_id),
                "employee_name": f"{r.employee.first_name} {r.employee.last_name}".strip() if r.employee else None,
                "employee_code": getattr(r.employee, "employee_id", None) if r.employee else None,
                "department": getattr(r.employee, "department", None) if r.employee else None,
                "status": r.status,
                "last_working_date": str(r.last_working_date),
                "reason": r.reason,
                "exit_type": getattr(r, "exit_type", "resignation"),
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]
        result = ExitListResponse(
            items=items,
            total=len(items),
            page=page,
            limit=limit,
            pages=1 if items else 0,
        )
    else:
        emp = await _own_employee(service, actor_id, company_id)
        try:
            own = await service.get_my_request(actor_id)
            items = (
                [
                    {
                        "id": str(own.id),
                        "employee_id": str(own.employee_id),
                        "status": own.status,
                        "last_working_date": str(own.last_working_date),
                        "reason": own.reason,
                        "exit_type": getattr(own, "exit_type", "resignation"),
                        "created_at": own.created_at.isoformat() if own.created_at else None,
                    }
                ]
                if own and own.employee_id == emp.id
                else []
            )
        except AppException as exc:
            if exc.status_code == 404:
                items = []
            else:
                raise
        result = ExitListResponse(
            items=items,
            total=len(items),
            page=1,
            limit=limit,
            pages=1 if items else 0,
        )
    return APIResponse[ExitListResponse](
        success=True,
        message="Exit requests retrieved successfully.",
        data=result,
        errors=None,
    )

@router.get(
    "/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExitResponse],
    summary="Get exit details by ID",
)
async def get_exit(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[ExitResponse]:
    """Retrieve full exit details. Redacts personal contact details for non-HR / non-self callers."""
    exit_obj = await _authorize_read(service, id, claims)
    res = await service.get_exit(id)
    actor_id, company_id, role = _tenant_context(claims, hide_platform=True)
    if role != "hr_admin":
        emp = await service.employee_repo.get_by_user_id(actor_id)
        if not emp or emp.id != exit_obj.employee_id:
            res = res.model_copy(update={"personal_email": None, "personal_phone": None})
    return APIResponse[ExitResponse](
        success=True,
        message="Exit details retrieved successfully.",
        data=res,
        errors=None,
    )

@router.patch(
    "/{id}/approve",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExitResponse],
    summary="HR approves exit request",
)
async def hr_approve(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_hr_admin)],
    service: Annotated[ExitService, Depends(get_exit_service)],
    remarks: str | None = Query(None),
) -> APIResponse[ExitResponse]:
    """HR approves candidate resignation request. Admin and HR only with tenant validation."""
    actor_id, company_id, _ = _tenant_context(claims, roles={"hr_admin"})
    await _tenant_exit(service, id, company_id)
    res = await service.hr_approve(id, remarks, actor_user_id=actor_id)
    return APIResponse[ExitResponse](
        success=True,
        message="Exit request approved by HR successfully.",
        data=res,
        errors=None,
    )

@router.patch(
    "/{id}/reject",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExitResponse],
    summary="HR rejects exit request",
)
async def hr_reject(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_hr_admin)],
    service: Annotated[ExitService, Depends(get_exit_service)],
    remarks: str | None = Query(None),
) -> APIResponse[ExitResponse]:
    """HR rejects resignation request. Admin and HR only with tenant validation."""
    actor_id, company_id, _ = _tenant_context(claims, roles={"hr_admin"})
    await _tenant_exit(service, id, company_id)
    res = await service.hr_reject(id, remarks, actor_user_id=actor_id)
    return APIResponse[ExitResponse](
        success=True,
        message="Exit request rejected by HR.",
        data=res,
        errors=None,
    )

@router.patch(
    "/{id}/start-notice-period",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExitResponse],
    summary="Start notice period",
)
async def start_notice_period(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_hr_admin)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[ExitResponse]:
    """HR triggers notice period status transition. Admin and HR only with tenant validation."""
    actor_id, company_id, _ = _tenant_context(claims, roles={"hr_admin"})
    await _tenant_exit(service, id, company_id)
    res = await service.start_notice_period(id, actor_user_id=actor_id)
    return APIResponse[ExitResponse](
        success=True,
        message="Notice period started successfully.",
        data=res,
        errors=None,
    )


@router.patch(
    "/{id}/notice-period",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExitResponse],
    summary="Adjust notice period (extension, early release, waiver, buyout)",
)
async def adjust_notice_period(
    id: uuid.UUID,
    payload: NoticePeriodAdjustmentRequest,
    claims: Annotated[dict, Depends(require_tenant_hr_admin)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[ExitResponse]:
    """Adjust notice period terms with HR authorization and audit trail (E18)."""
    actor_id, company_id, _ = _tenant_context(claims, roles={"hr_admin"})
    await _tenant_exit(service, id, company_id)
    res = await service.adjust_notice_period(id, payload, actor_user_id=actor_id)
    return APIResponse[ExitResponse](
        success=True,
        message="Notice period adjusted successfully.",
        data=res,
        errors=None,
    )

@router.patch(
    "/{id}/complete",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExitResponse],
    summary="Complete offboarding and deactivate account",
)
async def complete_exit(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_hr_admin)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[ExitResponse]:
    """Deactivate access at the authorized effective date; settlement follows its own workflow."""
    actor_id, company_id, _ = _tenant_context(claims, roles={"hr_admin"})
    await _tenant_exit(service, id, company_id)
    res = await service.complete_exit(id, actor_user_id=actor_id)
    return APIResponse[ExitResponse](
        success=True,
        message="Employment access was deactivated on the authorized effective date. Payroll settlement and optional offboarding tasks continue independently.",
        data=res,
        errors=None,
    )


# ---------------------------------------------------------------------------
# Manager Operations
# ---------------------------------------------------------------------------

@router.patch(
    "/{id}/manager-approve",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExitResponse],
    summary="Manager approves exit request",
)
async def manager_approve(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_exit_manager)],
    service: Annotated[ExitService, Depends(get_exit_service)],
    remarks: str | None = Query(None),
) -> APIResponse[ExitResponse]:
    """Manager approves employee resignation. Manager/HR/Admin only."""
    actor_user_id, company_id, _ = _tenant_context(claims, roles={"manager"})
    exit_obj = await _tenant_exit(service, id, company_id)
    await _direct_report(service, exit_obj, actor_user_id, company_id)
    res = await service.manager_approve(id, remarks, actor_user_id)
    return APIResponse[ExitResponse](
        success=True,
        message="Exit request approved by manager.",
        data=res,
        errors=None,
    )

@router.patch(
    "/{id}/manager-reject",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExitResponse],
    summary="Manager rejects exit request",
)
async def manager_reject(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_exit_manager)],
    service: Annotated[ExitService, Depends(get_exit_service)],
    remarks: str | None = Query(None),
) -> APIResponse[ExitResponse]:
    """Manager rejects employee resignation. Manager/HR/Admin only."""
    actor_user_id, company_id, _ = _tenant_context(claims, roles={"manager"})
    exit_obj = await _tenant_exit(service, id, company_id)
    await _direct_report(service, exit_obj, actor_user_id, company_id)
    res = await service.manager_reject(id, remarks, actor_user_id)
    return APIResponse[ExitResponse](
        success=True,
        message="Exit request rejected by manager.",
        data=res,
        errors=None,
    )

@router.patch(
    "/{id}/knowledge-transfer-complete",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[KTResponse],
    summary="Complete Knowledge Transfer handover details",
)
async def knowledge_transfer_complete(
    id: uuid.UUID,
    payload: KTCreate,
    claims: Annotated[dict, Depends(require_manager_or_hr_or_admin)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[KTResponse]:
    """Verify and complete candidate knowledge transfer details. Manager/HR/Admin only with tenant validation."""
    actor_id, company_id, role = _tenant_context(claims, roles={"hr_admin", "manager"})
    exit_obj = await _tenant_exit(service, id, company_id)
    if role == "manager":
        await _direct_report(service, exit_obj, actor_id, company_id)
    kt = await service.complete_kt(id, payload)
    return APIResponse[KTResponse](
        success=True,
        message="Knowledge Transfer handover details updated.",
        data=kt,
        errors=None,
    )


# ---------------------------------------------------------------------------
# Assets Operations
# ---------------------------------------------------------------------------

@router.get(
    "/{id}/assets",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[AssetReturnResponse]],
    summary="Get assets return checklist",
)
async def get_assets_checklist(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[list[AssetReturnResponse]]:
    """Get checklist details of assigned assets and return status.
    Validates tenant ownership and employee/HR/manager authorization."""
    await _authorize_read(service, id, claims)
    res = await service.get_assets(id)
    return APIResponse[list[AssetReturnResponse]](
        success=True,
        message="Asset return checklist retrieved.",
        data=res,
        errors=None,
    )

@router.patch(
    "/{id}/asset-return",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[AssetReturnResponse],
    summary="Update asset return status",
)
async def return_asset(
    id: uuid.UUID,
    payload: AssetReturnCreate,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[AssetReturnResponse]:
    """Verify and update company asset return status. Admin and HR only with tenant validation.
    Also syncs with canonical Asset Inventory when marked RETURNED."""
    actor_user_id, company_id, _ = _tenant_context(claims, roles={"hr_admin", "it_admin"})
    await _tenant_exit(service, id, company_id)
    res = await service.return_asset(id, payload, actor_user_id)
    return APIResponse[AssetReturnResponse](
        success=True,
        message="Asset return status updated.",
        data=res,
        errors=None,
    )


# ---------------------------------------------------------------------------
# No Dues & Clearances
# ---------------------------------------------------------------------------

@router.patch(
    "/{id}/clearance",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ClearanceResponse],
    summary="Update department dues clearance status",
)
async def update_clearance(
    id: uuid.UUID,
    payload: ClearanceUpdate,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[ClearanceResponse]:
    """Verify and check IT, HR, Finance, Admin clearance statuses. Admin and HR only with tenant validation.
    Creates auditable DepartmentalClearance records with approver identity and timestamp."""
    actor_user_id, company_id, role = _tenant_context(
        claims, roles={"hr_admin", "it_admin", "executive", "finance_admin", "payroll_admin", "org_owner", "manager"}
    )
    await _tenant_exit(service, id, company_id)
    res = await service.update_clearance(id, payload, actor_user_id, role)
    return APIResponse[ClearanceResponse](
        success=True,
        message="Department clearances status updated.",
        data=res,
        errors=None,
    )


_CLEARANCE_REQUIRED_ROLES: dict[str, list[str]] = {
    "IT": ["it_admin"],
    "HR": ["hr_admin"],
    "FINANCE": ["executive", "finance_admin", "hr_admin", "payroll_admin"],
    "ADMIN": ["executive", "hr_admin", "org_owner"],
    "MANAGER": ["manager"],
    "SECURITY": ["it_admin"],
}


@router.get(
    "/{id}/clearances",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get departmental clearances and legacy clearance summary",
)
async def get_exit_clearances(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[dict]:
    """Return all departmental clearance rows, legacy clearance summary, and required roles."""
    from sqlalchemy import select
    from app.models.exit import ClearanceRequest, DepartmentalClearance

    await _authorize_read(service, id, claims)
    dept_rows = (
        await service.session.execute(
            select(DepartmentalClearance)
            .where(DepartmentalClearance.exit_id == id)
            .order_by(DepartmentalClearance.department.asc())
        )
    ).scalars().all()
    legacy = (
        await service.session.execute(
            select(ClearanceRequest).where(ClearanceRequest.exit_id == id)
        )
    ).scalars().first()
    return APIResponse[dict](
        success=True,
        message="Exit clearances retrieved successfully.",
        data={
            "departmental_clearances": [
                {
                    "id": str(r.id),
                    "exit_id": str(r.exit_id),
                    "department": r.department,
                    "status": r.status,
                    "approver_id": str(r.approver_id) if r.approver_id else None,
                    "approver_name": getattr(r, "approver_name", None),
                    "approver_role": r.approver_role,
                    "comments": r.comments,
                    "evidence_reference": getattr(r, "evidence_reference", None),
                    "actioned_at": r.actioned_at.isoformat() if r.actioned_at else None,
                    "created_at": r.created_at.isoformat() if getattr(r, "created_at", None) else None,
                    "updated_at": r.updated_at.isoformat() if getattr(r, "updated_at", None) else None,
                }
                for r in dept_rows
            ],
            "clearances": ClearanceResponse.model_validate(legacy).model_dump(mode="json") if legacy else None,
            "overall_status": legacy.overall_status if legacy else "PENDING",
            "required_roles": _CLEARANCE_REQUIRED_ROLES,
        },
        errors=None,
    )


@router.get(
    "/{id}/exit-interview",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ExitInterviewResponse | None],
    summary="Get saved exit interview for an exit request",
)
async def get_exit_interview(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[ExitInterviewResponse | None]:
    """Return latest saved exit interview or null."""
    from sqlalchemy import select
    from app.models.exit import ExitInterview

    await _authorize_read(service, id, claims)
    row = (
        await service.session.execute(
            select(ExitInterview)
            .where(ExitInterview.exit_id == id)
            .order_by(ExitInterview.created_at.desc())
        )
    ).scalars().first()
    return APIResponse[ExitInterviewResponse | None](
        success=True,
        message="Exit interview retrieved successfully.",
        data=ExitInterviewResponse.model_validate(row) if row else None,
        errors=None,
    )


@router.get(
    "/{id}/knowledge-transfer",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[KTResponse | None],
    summary="Get saved knowledge transfer record for an exit request",
)
async def get_knowledge_transfer(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[KTResponse | None]:
    """Return saved knowledge transfer handover details or null."""
    from sqlalchemy import select
    from app.models.exit import KnowledgeTransfer

    await _authorize_read(service, id, claims)
    row = (
        await service.session.execute(
            select(KnowledgeTransfer).where(KnowledgeTransfer.exit_id == id)
        )
    ).scalars().first()
    return APIResponse[KTResponse | None](
        success=True,
        message="Knowledge transfer details retrieved successfully.",
        data=KTResponse.model_validate(row) if row else None,
        errors=None,
    )


# ---------------------------------------------------------------------------
# Exit Interview
# ---------------------------------------------------------------------------

@router.post(
    "/{id}/exit-interview",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[ExitInterviewResponse],
    summary="Submit Exit Interview details",
)
async def submit_exit_interview(
    id: uuid.UUID,
    payload: ExitInterviewCreate,
    claims: Annotated[dict, Depends(require_tenant_hr_admin)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[ExitInterviewResponse]:
    """Submit details of conducting exit interview. Admin and HR only with tenant validation."""
    actor_id, company_id, _ = _tenant_context(claims, roles={"hr_admin"})
    await _tenant_exit(service, id, company_id)
    res = await service.submit_exit_interview(id, payload, actor_user_id=actor_id)
    return APIResponse[ExitInterviewResponse](
        success=True,
        message="Exit interview submitted successfully.",
        data=res,
        errors=None,
    )


# ---------------------------------------------------------------------------
# Full & Final Settlement (FNF)
# ---------------------------------------------------------------------------

@router.get(
    "/{id}/fnf-preview",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[FnfPreviewResponse],
    summary="Preview automated FNF payroll settlement calculations",
)
async def get_fnf_preview(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[FnfPreviewResponse]:
    """Auto-calculate Gratuity, Leave Encashment, Pending Salary, Notice Recovery, and Loan Recovery for FNF."""
    from app.api.payroll.permissions import (
        PAYROLL_FNF_APPROVE,
        PAYROLL_FNF_MANAGE,
        PAYROLL_READ,
        _require_payroll_permission,
        _require_tenant_id,
    )

    _tenant_context(claims)
    _require_payroll_permission(claims, PAYROLL_FNF_MANAGE, PAYROLL_FNF_APPROVE, PAYROLL_READ)
    company_id = _require_tenant_id(claims)
    await _tenant_exit(service, id, company_id)

    res = await service.get_fnf_preview(id)
    return APIResponse[FnfPreviewResponse](
        success=True,
        message="FNF settlement calculation preview generated successfully.",
        data=res,
        errors=None,
    )


@router.patch(
    "/{id}/fnf",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[FnfResponse],
    summary="Submit FNF payroll settlement details",
)
async def submit_fnf(
    id: uuid.UUID,
    payload: FnfCreate,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[FnfResponse]:
    """HR creates/calculates FNF settlement numbers with tenant isolation and approval workflow."""
    from app.api.payroll.permissions import PAYROLL_FNF_MANAGE, _require_payroll_permission, _require_tenant_id

    actor_id, _, role = _tenant_context(claims)
    _require_payroll_permission(claims, PAYROLL_FNF_MANAGE)
    company_id = _require_tenant_id(claims)
    await _tenant_exit(service, id, company_id)
    res = await service.submit_fnf(
        id, payload, actor_user_id=actor_id, actor_role=role, actor_company_id=company_id
    )
    return APIResponse[FnfResponse](
        success=True,
        message="Full & Final settlement details updated.",
        data=res,
        errors=None,
    )


# ---------------------------------------------------------------------------
# FNF Payment Confirmation
# ---------------------------------------------------------------------------

from pydantic import BaseModel, Field
from decimal import Decimal
from datetime import date


class FnfPaymentConfirmRequest(BaseModel):
    payment_reference: str = Field(..., min_length=4, max_length=100, description="Payment reference used for authorized manual reconciliation")
    payment_amount: Decimal = Field(..., gt=0, decimal_places=2, description="Actual confirmed payment amount in INR")
    payment_date: date = Field(..., description="Date of payment")
    bank_utr: str = Field(..., min_length=4, max_length=100, description="Bank UTR required for authorized manual reconciliation")
    remarks: str | None = Field(None, max_length=1000)


@router.post(
    "/{id}/fnf/confirm-payment",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[FnfResponse],
    summary="Record authorized manual reconciliation of an FNF payment",
)
async def confirm_fnf_payment(
    id: uuid.UUID,
    payload: FnfPaymentConfirmRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[FnfResponse]:
    """Confirm FNF payment with full audit trail, maker-checker, exact amount, and UTR."""
    from app.api.payroll.permissions import (
        PAYROLL_PAYMENT_RECONCILE,
        _require_payroll_permission,
        _require_tenant_id,
    )

    actor_user_id, _, role = _tenant_context(claims)
    _require_payroll_permission(claims, PAYROLL_PAYMENT_RECONCILE)
    company_id = _require_tenant_id(claims)
    await _tenant_exit(service, id, company_id)
    if not payload.remarks or not payload.remarks.strip():
        raise AppException(message="Authorized bank reconciliation evidence is required in remarks.", status_code=422)
    if len(payload.payment_reference.strip()) < 4 or len(payload.bank_utr.strip()) < 4:
        raise AppException(message="Payment reference and bank UTR are required.", status_code=422)

    res = await service.confirm_fnf_payment(
        exit_uuid=id,
        payment_reference=payload.payment_reference,
        payment_amount=payload.payment_amount,
        payment_date=payload.payment_date,
        actor_user_id=actor_user_id,
        actor_role=role,
        bank_utr=payload.bank_utr,
        remarks=payload.remarks.strip(),
    )
    return APIResponse[FnfResponse](
        success=True,
        message="FNF payment reconciliation recorded by an authorized finance user.",
        data=res,
        errors=None,
    )


# ---------------------------------------------------------------------------
# Relieving Letters & Exit Documents
# ---------------------------------------------------------------------------

@router.get(
    "/{id}/documents",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[ExitDocumentResponse]],
    summary="Get generated exit documents",
)
async def get_exit_documents(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[list[ExitDocumentResponse]]:
    """Retrieve experience, relieving letters, and salary certificates for the exit request.
    Validates tenant ownership and employee/HR/manager authorization."""
    await _authorize_read(service, id, claims)
    res = await service.get_documents(id)
    return APIResponse[list[ExitDocumentResponse]](
        success=True,
        message="Generated exit documents retrieved.",
        data=res,
        errors=None,
    )

@router.post(
    "/{id}/generate-documents",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[list[ExitDocumentResponse]],
    summary="Generate exit documents",
)
async def generate_exit_documents(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_hr_admin)],
    service: Annotated[ExitService, Depends(get_exit_service)],
) -> APIResponse[list[ExitDocumentResponse]]:
    """Trigger generation of Relieving and Experience letters. Admin and HR only with tenant validation."""
    actor_id, company_id, _ = _tenant_context(claims, roles={"hr_admin"})
    await _tenant_exit(service, id, company_id)
    res = await service.generate_exit_documents(id, actor_id=actor_id)
    return APIResponse[list[ExitDocumentResponse]](
        success=True,
        message="Exit documents generated successfully.",
        data=res,
        errors=None,
    )
