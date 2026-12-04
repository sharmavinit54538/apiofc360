"""Employee Referrals API routes."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel

from app.core.rbac import (
    require_recruitment_reader,
    require_recruitment_writer,
    require_tenant_employee_or_above,
)
from app.schemas.auth import APIResponse
from app.schemas.recruitment import (
    CandidateReferralCreate,
    CandidateReferralResponse,
    EmployeeReferralLinkResponse,
    EmployeeReferralSubmitRequest,
)
from app.services.recruitment_service import RecruitmentService, get_recruitment_service

router = APIRouter(prefix="/referrals", tags=["Employee Referrals"])


class ReferralStatusUpdate(BaseModel):
    status: str
    reward_status: str | None = None


def _company_id(claims: dict) -> uuid.UUID:
    return uuid.UUID(str(claims["company_id"]))


def _user_id(claims: dict) -> uuid.UUID:
    return uuid.UUID(str(claims["sub"]))


@router.get(
    "/jobs",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[dict]],
    summary="List open referral-eligible jobs for employees",
)
async def list_referral_jobs(
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[list[dict]]:
    """List published jobs in the employee's company with referrals enabled."""
    jobs = await service.list_referral_jobs_for_employee(_company_id(claims))
    return APIResponse[list[dict]](
        success=True,
        message="Referral jobs retrieved successfully.",
        data=jobs,
        errors=None,
    )


@router.get(
    "/me",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List current employee's submitted referrals",
)
async def list_my_referrals(
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1),
) -> APIResponse[dict]:
    """List referrals submitted by or attributed to the authenticated employee."""
    res = await service.list_my_referrals(
        user_id=_user_id(claims),
        company_id=_company_id(claims),
        page=page,
        limit=limit,
    )
    return APIResponse[dict](
        success=True,
        message="Your referrals retrieved successfully.",
        data=res,
        errors=None,
    )


@router.get(
    "/link/{job_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[EmployeeReferralLinkResponse],
    summary="Get or create unique referral link for an employee and job",
)
async def get_employee_referral_link(
    job_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[EmployeeReferralLinkResponse]:
    """Generate or fetch an opaque employee-specific referral URL for a published job."""
    link = await service.get_or_create_employee_referral_link(
        user_id=_user_id(claims),
        company_id=_company_id(claims),
        job_id=job_id,
    )
    return APIResponse[EmployeeReferralLinkResponse](
        success=True,
        message="Referral link generated successfully.",
        data=link,
        errors=None,
    )


@router.post(
    "/submit",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[CandidateReferralResponse],
    summary="Employee submits a candidate referral",
)
async def submit_employee_referral(
    payload: EmployeeReferralSubmitRequest,
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[CandidateReferralResponse]:
    """Allow authenticated company employees to refer a candidate while enforcing duplicate/self-referral rules."""
    ref = await service.submit_employee_referral(
        user_id=_user_id(claims),
        company_id=_company_id(claims),
        payload=payload,
    )
    return APIResponse[CandidateReferralResponse](
        success=True,
        message="Employee referral submitted successfully.",
        data=ref,
        errors=None,
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[CandidateReferralResponse],
    summary="Create referral record (HR/Admin)",
)
async def create_referral(
    payload: CandidateReferralCreate,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[CandidateReferralResponse]:
    """Submit an employee referral record as HR/Admin/Permitted Manager."""
    ref = await service.create_referral(payload, company_id=_company_id(claims))
    return APIResponse[CandidateReferralResponse](
        success=True,
        message="Employee referral submitted successfully.",
        data=ref,
        errors=None,
    )


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List all company employee referrals",
)
async def list_referrals(
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1),
) -> APIResponse[dict]:
    """List referrals scoped to the authenticated tenant company."""
    res = await service.list_referrals(page, limit, company_id=_company_id(claims))
    return APIResponse[dict](
        success=True,
        message="Employee referrals retrieved successfully.",
        data=res,
        errors=None,
    )


@router.put(
    "/{id}/status",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CandidateReferralResponse],
    summary="Update employee referral status",
)
async def update_referral_status(
    id: uuid.UUID,
    payload: ReferralStatusUpdate,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[CandidateReferralResponse]:
    """Update referral and bonus payout status scoped to the tenant company."""
    ref = await service.update_referral_status(
        id,
        payload.status,
        payload.reward_status,
        company_id=_company_id(claims),
    )
    return APIResponse[CandidateReferralResponse](
        success=True,
        message="Referral status updated successfully.",
        data=ref,
        errors=None,
    )
