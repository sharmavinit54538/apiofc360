"""Interview Management API routes."""

import uuid
from typing import Annotated

from fastapi import Body, HTTPException, APIRouter, Depends, Form, Query, status
from app.core.exceptions import AppException

from app.core.rbac import require_tenant_admin
from app.middleware.auth import get_current_user_claims_optional
from app.schemas.auth import APIResponse
from app.schemas.recruitment import (
    CompleteRoundRequest,
    InterviewResponse,
    InterviewScheduleCreate,
    InterviewScheduleResponse,
    InterviewJoinResponse,
)
from app.services.recruitment_service import RecruitmentService, get_recruitment_service

router = APIRouter(tags=["Interview Management"])

@router.post(
    "/applications/{id}/send-interview",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[InterviewResponse],
    summary="Initiate interview process",
)
async def send_interview(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    round_names: list[str] | None = Query(None),
    body: dict | None = Body(None),
) -> APIResponse[InterviewResponse]:
    """Create interview record, configured rounds, and send invitation email. Admin and HR only."""
    from app.services.ai_interview_service import tenant
    company_id, user_id = tenant(claims)
    names = round_names or (body or {}).get("round_names")
    if isinstance(names, str):
        names = [names]
    if (not isinstance(names, list) or not 1 <= len(names) <= 10 or
            not all(isinstance(n,str) and 1 <= len(n.strip()) <= 100 for n in names)):
        raise HTTPException(422,"Supply one to ten round names")
    interview = await service.initiate_interview(user_id, id, [n.strip() for n in names], company_id)
    return APIResponse[InterviewResponse](
        success=True,
        message="Invitation sent." if interview.email_sent else "Interview created. Copy the booking URL.",
        data=interview,
        errors=None,
    )

@router.post(
    "/interviews/schedule",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[InterviewScheduleResponse],
    summary="Candidate books interview schedule slot using invitation token",
)
async def schedule_interview_slot(
    payload: InterviewScheduleCreate,
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[InterviewScheduleResponse]:
    """Candidate schedules slot using secure invitation token. Validates token ownership, expiry, and session status. Public / Unauthenticated endpoint."""
    if not payload.invitation_token:
        raise AppException(message="Invitation token is required.", status_code=status.HTTP_400_BAD_REQUEST)
    sched = await service.book_interview_schedule_by_token(payload)
    return APIResponse[InterviewScheduleResponse](
        success=True,
        message="Interview scheduled successfully.",
        data=sched,
        errors=None,
    )

@router.get(
    "/interviews",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[InterviewResponse]],
    summary="List all interviews",
)
async def list_interviews(
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    status_filter: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
) -> APIResponse[list[InterviewResponse]]:
    """List interviews. Admin and HR only."""
    result = await service.list_interviews(status_filter, page, limit)
    return APIResponse[list[InterviewResponse]](
        success=True,
        message="Interviews retrieved successfully.",
        data=result,
        errors=None,
    )

@router.get(
    "/interviews/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[InterviewResponse],
    summary="Get interview details",
)
async def get_interview(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[InterviewResponse]:
    """Retrieve full interview rounds and schedules tracking. Admin and HR only."""
    interview = await service.get_interview(id)
    return APIResponse[InterviewResponse](
        success=True,
        message="Interview details retrieved successfully.",
        data=interview,
        errors=None,
    )

@router.patch(
    "/interviews/rounds/{round_id}/pass",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[InterviewResponse],
    summary="Pass interview round",
)
async def pass_round(
    round_id: uuid.UUID,
    payload: CompleteRoundRequest,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[InterviewResponse]:
    """Mark interview round as passed. Transitions to next round index or completes interview. Admin and HR only."""
    interview = await service.complete_interview_round(round_id, "PASSED", payload)
    return APIResponse[InterviewResponse](
        success=True,
        message="Round passed successfully.",
        data=interview,
        errors=None,
    )

@router.patch(
    "/interviews/rounds/{round_id}/reject",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[InterviewResponse],
    summary="Reject interview round",
)
async def reject_round(
    round_id: uuid.UUID,
    payload: CompleteRoundRequest,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[InterviewResponse]:
    """Mark interview round as rejected. Rejects candidate application. Admin and HR only."""
    interview = await service.complete_interview_round(round_id, "REJECTED", payload)
    return APIResponse[InterviewResponse](
        success=True,
        message="Round rejected. Candidate application updated to REJECTED.",
        data=interview,
        errors=None,
    )

@router.patch(
    "/interviews/rounds/{round_id}/hold",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[InterviewResponse],
    summary="Hold interview round",
)
async def hold_round(
    round_id: uuid.UUID,
    payload: CompleteRoundRequest,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[InterviewResponse]:
    """Mark interview round status as Hold. Admin and HR only."""
    interview = await service.complete_interview_round(round_id, "HOLD", payload)
    return APIResponse[InterviewResponse](
        success=True,
        message="Round put on hold.",
        data=interview,
        errors=None,
    )


# ===================================================================
# Candidate Interview Access Endpoints
# ===================================================================

@router.get(
    "/interviews/join/{token}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[InterviewJoinResponse],
    summary="Validate interview invitation token and get join details",
)
async def validate_interview_invitation(
    token: str,
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[InterviewJoinResponse]:
    """Validate candidate interview invitation token and return join details. Public / Unauthenticated."""
    join_details = await service.validate_interview_invitation(token)
    return APIResponse[InterviewJoinResponse](
        success=True,
        message="Invitation validated successfully.",
        data=join_details,
        errors=None,
    )


@router.post(
    "/interviews/join/{token}/device-check",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Complete device check for interview",
)
async def complete_device_check(
    token: str,
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    has_camera: bool = Form(...),
    has_microphone: bool = Form(...),
    camera_test_passed: bool = Form(...),
    microphone_test_passed: bool = Form(...),
    browser_info: str = Form(...),
) -> APIResponse[dict]:
    """Record candidate device check results. Public / Unauthenticated."""
    result = await service.complete_interview_device_check(
        token, has_camera, has_microphone, camera_test_passed, microphone_test_passed, browser_info
    )
    return APIResponse[dict](
        success=True,
        message="Device check completed.",
        data=result,
        errors=None,
    )


@router.post(
    "/interviews/join/{token}/consent",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Record candidate consent for interview recording",
)
async def record_consent(
    token: str,
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    consent_given: bool = Form(...),
) -> APIResponse[dict]:
    """Record candidate consent for interview recording. Public / Unauthenticated."""
    result = await service.record_interview_consent(token, consent_given)
    return APIResponse[dict](
        success=True,
        message="Consent recorded." if consent_given else "Consent declined.",
        data=result,
        errors=None,
    )


@router.post(
    "/interviews/join/{token}/start",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Start interview session",
)
async def start_interview_session(
    token: str,
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[dict]:
    """Start the interview session and return first question. Public / Unauthenticated."""
    result = await service.start_candidate_interview_session(token)
    return APIResponse[dict](
        success=True,
        message="Interview session started.",
        data=result,
        errors=None,
    )


# Public scheduling and AI are separate invitation types.
from datetime import datetime, timedelta, timezone
from pydantic import BaseModel
from app.models.recruitment import InterviewSchedule, Interview, InterviewRound, Application, Job
from app.models.company import Company
from app.services.ai_interview_service import AIInterviewService, now, require


class BookingBody(BaseModel):
    slot_id: str | None = None
    start_time: datetime | None = None
    timezone: str | None = None


async def _booking(token, service, body=None):
    api = AIInterviewService(service.session)
    schedule = await api.one(InterviewSchedule, invitation_token=token, lock=body is not None)
    require(schedule.invitation_expires_at and schedule.invitation_expires_at>now(), "Booking expired",410)
    parent = await api.one(Interview, id=schedule.interview_id)
    require(parent.company_id and parent.status not in {"COMPLETED","CANCELLED","REJECTED"}, "Interview closed",410)
    rnd = await api.one(InterviewRound,id=schedule.round_id,interview_id=parent.id)
    app = await api.one(Application,id=parent.application_id,company_id=parent.company_id)
    company = await api.one(Company,id=parent.company_id)
    job = await api.one(Job,id=app.job_id,company_id=parent.company_id)
    start = datetime.combine(schedule.interview_date, schedule.interview_time,
                             tzinfo=timezone(timedelta(hours=5,minutes=30)))
    slot = dict(id=str(schedule.id),slot_id=str(schedule.id),start_time=start.isoformat(),
                end_time=(start+timedelta(minutes=45)).isoformat(),timezone="Asia/Kolkata",
                meeting_url=schedule.meeting_url,office_address=schedule.office_address)
    if body is not None:
        require(body.slot_id or body.start_time,"Select an offered slot",422)
        require((not body.slot_id or body.slot_id==str(schedule.id))
                and (not body.start_time or body.start_time==start), "Slot unavailable",409)
        if not schedule.invitation_used_at:
            require(start>now(), "Slot passed. Please contact HR.",409)
            schedule.invitation_used_at=now()
            await service.session.commit()
    booked = bool(schedule.invitation_used_at)
    return {"success": True, "data":dict(candidate_name=f"{app.first_name} {app.last_name}",
        job_title=job.title,company_name=company.name,round_name=rnd.round_name,mode=schedule.mode,duration_minutes=45,
        status="BOOKED" if booked else "PENDING" if start>now() else "EXPIRED",
        available_slots=[] if booked or start<=now() else [slot], booked_slot=slot if booked else None)}


@router.get("/interview-booking/{token}")
async def booking(token: str, service: Annotated[RecruitmentService, Depends(get_recruitment_service)]):
    return await _booking(token, service)


@router.post("/interview-booking/{token}/confirm")
@router.post("/interview-booking/{token}/book")
async def confirm_booking(token: str, body: BookingBody,
                          service: Annotated[RecruitmentService, Depends(get_recruitment_service)]):
    return await _booking(token, service, body)
