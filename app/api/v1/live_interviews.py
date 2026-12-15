"""Public capability links and authenticated HR interview reports."""
from __future__ import annotations

import uuid
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, StrictBool, model_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.rate_limiter import rate_limit_check
from app.core.rbac import require_tenant_admin
from app.db.database import get_db_session
from app.models.recruitment import Application, Interview, Job
from app.models.interview_recording import InterviewRecording, RecordingAccessLog
from app.services.ai_interview_service import AIInterviewService, Invite, Run, now, require, tenant
from app.services.interview_media import private_path


async def service(db: Annotated[AsyncSession, Depends(get_db_session)]):
    return AIInterviewService(db)


async def private(request: Request, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    await rate_limit_check("ai_interview", request, limit=90, window_seconds=60)


router = APIRouter(prefix="/ai-interview", tags=["AI interviews"], dependencies=[Depends(private)])
HR = Annotated[dict, Depends(require_tenant_admin)]
Service = Annotated[AIInterviewService, Depends(service)]


def ok(data):
    return {"success":True, "message":"OK", "data":data}


class InviteBody(BaseModel):
    application_id: uuid.UUID
    interview_type: Literal["TEXT","VIDEO"] = "TEXT"


class AnswerBody(BaseModel):
    question_id: uuid.UUID
    answer_text: str = Field(min_length=1, max_length=12000)
    duration_seconds: int = Field(0, ge=0, le=3600)

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_answer(cls, data):
        # Keep canonical field precedence when an older client sends both fields.
        if isinstance(data, dict) and "answer_text" not in data and "candidate_response" in data:
            return {**data, "answer_text": data["candidate_response"]}
        return data


class DeviceBody(BaseModel):
    has_camera: StrictBool
    has_microphone: StrictBool
    camera_test_passed: StrictBool
    microphone_test_passed: StrictBool

    def passed(self):
        return all(self.model_dump().values())


class ConsentBody(BaseModel):
    consent_given: StrictBool


class HumanBody(BaseModel):
    reason: str | None = Field(None, max_length=750)


class DecisionBody(HumanBody):
    action: Literal["SHORTLIST","REJECT"]


@router.post("/invite", status_code=201)
async def invite(body: InviteBody, claims: HR, api: Service):
    return ok(await api.invite(claims, body.application_id, body.interview_type))


@router.get("/sessions/{token}")
async def session(token: str, api: Service):
    return ok(await api.state(token))


@router.post("/sessions/{token}/device-check")
async def device(token: str, body: DeviceBody, api: Service):
    return ok(await api.prepare(token,"device_check",body.passed()))


@router.post("/sessions/{token}/consent")
async def consent(token: str, body: ConsentBody, api: Service):
    return ok(await api.prepare(token,"consent",body.consent_given))


@router.post("/sessions/{token}/start")
async def start(token: str, api: Service):
    return ok(await api.start(token))


@router.post("/sessions/{token}/answer")
async def answer(token: str, body: AnswerBody, api: Service):
    return ok(await api.answer(token,body.question_id,body.answer_text,body.duration_seconds))


@router.post("/sessions/{token}/complete")
async def complete(token: str, api: Service):
    view = await api.state(token)
    require(view["completed"], "Answer all questions before completing", 409)
    return ok(view)


@router.post("/sessions/{token}/request-human")
async def human(token: str, body: HumanBody, api: Service):
    return ok(await api.request_human(token,body.reason))


@router.get("/results")
async def results(claims: HR, api: Service, job_id: uuid.UUID | None=None, page: int=Query(1,ge=1),
                  limit: int=Query(50,ge=1,le=100),
                  status: Literal["SCHEDULED","IN_PROGRESS","COMPLETED","EXPIRED","CANCELLED","HUMAN_REQUESTED"] | None=None,
                  search: str | None=Query(None,max_length=120)):
    cid,_ = tenant(claims)
    query = select(Run).join(Invite, Invite.round_id==Run.interview_round_id).where(
        Run.company_id==cid, Invite.company_id==cid, Invite.candidate_id==Run.candidate_id,
        Invite.token.like("ai:%"))
    if job_id:
        query = query.where(Run.job_id==job_id)
    at = now()
    if status == "EXPIRED":
        query = query.where(Run.status.in_(["SCHEDULED", "IN_PROGRESS"]), Invite.expires_at <= at)
    elif status:
        query = query.where(Run.status == status)
        if status in {"SCHEDULED", "IN_PROGRESS"}:
            query = query.where(Invite.expires_at > at)
    term = (search or "").strip()
    if term:
        require("\x00" not in term, "Invalid search", 422)
        query = (query.join(Interview, and_(Interview.id == Invite.interview_id, Interview.company_id == cid))
                 .join(Application, and_(Application.id == Interview.application_id, Application.company_id == cid,
                                         Application.candidate_id == Run.candidate_id, Application.job_id == Run.job_id))
                 .join(Job, and_(Job.id == Run.job_id, Job.company_id == cid))
                 .where(or_(func.concat_ws(" ", Application.first_name, Application.last_name)
                            .icontains(term, autoescape=True), Job.title.icontains(term, autoescape=True))))
    count = await api.db.scalar(select(func.count()).select_from(query.subquery()))
    rows = (await api.db.scalars(query.order_by(Run.created_at.desc(), Run.id.desc()).offset((page-1)*limit).limit(limit))).all()
    return ok(dict(items=await api.batch_results(rows, at=at), total=count, page=page, limit=limit))


@router.get("/results/{sid}")
async def result(sid: uuid.UUID, claims: HR, api: Service):
    cid,_ = tenant(claims)
    return ok(await api.result(await api.one(Run, id=sid, company_id=cid)))


@router.post("/results/{sid}/decision")
async def decision(sid: uuid.UUID, body: DecisionBody, claims: HR, api: Service):
    return ok(await api.decision(claims,sid,body.action,(body.reason or "").strip()))


@router.post("/results/{sid}/revoke")
async def revoke(sid: uuid.UUID, claims: HR, api: Service):
    return ok(await api.revoke(claims, sid))


@router.get("/recordings/{clip_id}")
async def playback(clip_id: uuid.UUID, claims: HR, api: Service):
    cid,actor = tenant(claims)
    clip = await api.one(InterviewRecording, id=clip_id, company_id=cid, storage_provider="local",
                         status="COMPLETED", consent_given=True, media_type="VIDEO")
    require(clip.expires_at and clip.expires_at>now() and not clip.gdpr_deletion_requested, "Recording expired", 410)
    try:
        parts = clip.storage_key.split("/")
        require(len(parts)==4 and clip.storage_key==f"{cid}/{clip.session_id}/{uuid.UUID(parts[2])}/{uuid.UUID(parts[3][:-5])}.webm")
    except ValueError:
        raise HTTPException(404, "Recording unavailable") from None
    path = private_path(settings, clip.storage_key)
    require(path.is_file(), "Recording unavailable")
    api.db.add(RecordingAccessLog(id=uuid.uuid4(), recording_id=clip.id, accessed_by=actor,
                                  action="STREAM", access_method="API", success=True))
    await api.db.commit()
    return FileResponse(path, media_type="video/webm",
                        headers={"Cache-Control":"private, no-store", "X-Content-Type-Options":"nosniff"})
