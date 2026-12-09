"""Job Requisitions read endpoints."""

from __future__ import annotations

from typing import Annotated
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.rbac import reject_super_admin_operational_access
from app.middleware.auth import get_current_user_claims
from app.schemas.auth import APIResponse
from app.schemas.recruitment import JobRequisitionResponse
from app.services.recruitment_service import RecruitmentService, get_recruitment_service

router = APIRouter(prefix="/requisitions")

_REQUISITION_READER_ROLES = {"hr_admin", "it_admin", "manager", "recruiter", "executive"}


def _require_reader_company_id(claims: Annotated[dict, Depends(get_current_user_claims)]) -> uuid.UUID:
    reject_super_admin_operational_access(claims)
    role = str(claims.get("role") or "").strip().lower()
    if role not in _REQUISITION_READER_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only authorized organization HR, manager, or recruiter users may view job requisitions.",
        )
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


@router.get(
    "/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobRequisitionResponse],
    summary="Retrieve job requisition details",
)
async def get_requisition(
    id: uuid.UUID,
    company_id: Annotated[uuid.UUID, Depends(_require_reader_company_id)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[JobRequisitionResponse]:
    """Get requisition details within the caller's tenant."""
    req = await service.get_requisition(id, company_id=company_id)
    return APIResponse[JobRequisitionResponse](
        success=True,
        message="Job requisition retrieved successfully.",
        data=req,
        errors=None,
    )


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List job requisitions with status filter",
)
async def list_requisitions(
    company_id: Annotated[uuid.UUID, Depends(_require_reader_company_id)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    status: str | None = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1),
) -> APIResponse[dict]:
    """List job requisitions within the caller's tenant."""
    res = await service.list_requisitions(status, page, limit, company_id=company_id)
    return APIResponse[dict](
        success=True,
        message="Job requisitions retrieved successfully.",
        data=res,
        errors=None,
    )
