"""Job Requisitions create, workflow, approval, and atomic conversion endpoints."""

from __future__ import annotations

from typing import Annotated
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.core.rbac import (
    reject_super_admin_operational_access,
    require_recruitment_writer,
    require_tenant_admin,
)
from app.middleware.auth import get_current_user_claims
from app.schemas.auth import APIResponse
from app.schemas.recruitment import (
    JobRequisitionCreate,
    JobRequisitionResponse,
    RequisitionApproval,
    RequisitionConvertToJobRequest,
    RequisitionConvertToJobResponse,
    RequisitionStatusUpdateRequest,
)
from app.services.recruitment_service import RecruitmentService, get_recruitment_service

router = APIRouter(prefix="/requisitions")

_REQUISITION_REQUESTER_ROLES = {"hr_admin", "it_admin", "manager", "recruiter", "executive"}


def _require_requisition_requester(claims: Annotated[dict, Depends(get_current_user_claims)]) -> dict:
    reject_super_admin_operational_access(claims)
    role = str(claims.get("role") or "").strip().lower()
    if role not in _REQUISITION_REQUESTER_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only authorized organization HR, manager, or recruiter users may create job requisitions.",
        )
    return claims


def _require_company_id(claims: dict) -> uuid.UUID:
    reject_super_admin_operational_access(claims)
    raw = claims.get("company_id") if isinstance(claims, dict) else None
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant company context is required.",
        )
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid company context in token.",
        ) from exc


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[JobRequisitionResponse],
    summary="Create a new job requisition",
)
async def create_requisition(
    payload: JobRequisitionCreate,
    request: Request,
    claims: Annotated[dict, Depends(_require_requisition_requester)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[JobRequisitionResponse]:
    """Create a job requisition scoped strictly to the caller's tenant."""
    user_id = uuid.UUID(claims["sub"])
    company_id = _require_company_id(claims)
    req = await service.create_requisition(
        user_id,
        payload,
        company_id=company_id,
        actor_role=str(claims.get("role") or "REQUESTER"),
        idempotency_key=request.headers.get("Idempotency-Key"),
    )
    return APIResponse[JobRequisitionResponse](
        success=True,
        message="Job requisition submitted successfully.",
        data=req,
        errors=None,
    )


@router.patch(
    "/{id}/status",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobRequisitionResponse],
    summary="Transition requisition workflow status",
)
async def update_requisition_status(
    id: uuid.UUID,
    payload: RequisitionStatusUpdateRequest,
    claims: Annotated[dict, Depends(_require_requisition_requester)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[JobRequisitionResponse]:
    """Transition requisition workflow status; approval/rejection requires tenant admin role."""
    norm = payload.status.strip().upper().replace(" ", "_")
    role = str(claims.get("role") or "").strip().lower()
    if norm in {"APPROVED", "REJECTED"} and role not in {"hr_admin", "it_admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only tenant HR or IT Admin can approve or reject a requisition.",
        )
    user_id = uuid.UUID(claims["sub"])
    company_id = _require_company_id(claims)
    req = await service.update_requisition_status(
        user_id=user_id,
        req_uuid=id,
        target_status=norm,
        comment=payload.comment,
        company_id=company_id,
        actor_role=role,
    )
    return APIResponse[JobRequisitionResponse](
        success=True,
        message=f"Job requisition status updated to {req.status}.",
        data=req,
        errors=None,
    )


@router.post(
    "/{id}/approve",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobRequisitionResponse],
    summary="Approve or reject a job requisition",
)
async def approve_requisition(
    id: uuid.UUID,
    payload: RequisitionApproval,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[JobRequisitionResponse]:
    """Approve or reject a job requisition, optionally converting it to a job atomically."""
    if payload.requisition_id is not None and payload.requisition_id != id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path requisition ID does not match payload requisition_id.",
        )
    user_id = uuid.UUID(claims["sub"])
    company_id = _require_company_id(claims)
    req = await service.approve_requisition(
        user_id=user_id,
        req_uuid=id,
        approve=payload.approve,
        location=payload.location,
        employment_type=payload.employment_type,
        comment=payload.comment,
        company_id=company_id,
        create_job=bool(payload.create_job),
        office_location_id=payload.office_location_id,
        branch_id=payload.branch_id,
        actor_role=str(claims.get("role") or "APPROVER"),
    )
    msg = (
        "Job requisition approved and converted to job."
        if payload.approve and req.converted_job_id
        else ("Job requisition approved." if payload.approve else "Job requisition rejected.")
    )
    return APIResponse[JobRequisitionResponse](
        success=True,
        message=msg,
        data=req,
        errors=None,
    )


@router.post(
    "/{id}/convert-to-job",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[RequisitionConvertToJobResponse],
    summary="Atomically convert an approved requisition into a linked job posting",
)
async def convert_requisition_to_job(
    id: uuid.UUID,
    payload: RequisitionConvertToJobRequest,
    request: Request,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[RequisitionConvertToJobResponse]:
    """Create and link a Job from an APPROVED/PARTIALLY_FILLED JobRequisition in a single transaction."""
    user_id = uuid.UUID(claims["sub"])
    company_id = _require_company_id(claims)
    res = await service.convert_requisition_to_job(
        user_id=user_id,
        req_uuid=id,
        payload=payload,
        company_id=company_id,
        actor_role=str(claims.get("role") or "RECRUITER"),
        idempotency_key=request.headers.get("Idempotency-Key"),
    )
    return APIResponse[RequisitionConvertToJobResponse](
        success=True,
        message="Job created and linked to requisition atomically." if res.created else "Idempotent job conversion returned existing linked job.",
        data=res,
        errors=None,
    )
