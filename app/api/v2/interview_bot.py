"""V2 aliases. Admission and writes share the v1 state machine."""
from __future__ import annotations

import uuid
from typing import Literal
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select

from app.api.v1.live_interviews import AnswerBody, HR, Service, ok, private
from app.services.ai_interview_service import Application, Run, require, tenant

router = APIRouter(prefix="/interview-bot", tags=["AI Interview Bot v2"], dependencies=[Depends(private)])


class InitSessionRequest(BaseModel):
    candidate_id: uuid.UUID
    job_id: uuid.UUID
    round_id: uuid.UUID | None = None
    interview_type: Literal["VIDEO","TEXT","TECHNICAL","BEHAVIORAL","CODING"] = "TEXT"


class Alert(BaseModel):
    alert_type: Literal["TAB_SWITCH","WEBCAM_DEV","FACE_LOSS","VOICE_INTERRUPT"]


def token(invitation_token: str | None = Query(None), x_interview_token: str | None = Header(None)):
    value = x_interview_token or invitation_token
    if not value:
        raise HTTPException(403, "Interview invitation required")
    return value


@router.post("/sessions", status_code=201)
async def initialize(body: InitSessionRequest, claims: HR, api: Service):
    cid,_ = tenant(claims)
    app = await api.one(Application, company_id=cid, candidate_id=body.candidate_id, job_id=body.job_id)
    return ok(await api.invite(claims,app.id,"VIDEO" if body.interview_type=="VIDEO" else "TEXT",body.round_id))


@router.post("/sessions/{session_id}/start")
async def start(session_id: uuid.UUID, api: Service, key: str=Depends(token)):
    return ok(await api.start(key,session_id))


@router.post("/sessions/{session_id}/answer")
async def answer(session_id: uuid.UUID, body: AnswerBody, api: Service, key: str=Depends(token)):
    return ok(await api.answer(key,body.question_id,body.answer_text,body.duration_seconds,session_id))


@router.post("/sessions/{session_id}/proctor-alert")
async def alert(session_id: uuid.UUID, body: Alert, api: Service, key: str=Depends(token)):
    return ok(await api.alert(key,session_id,body.alert_type))


@router.post("/sessions/{session_id}/finalize")
async def finalize(session_id: uuid.UUID, claims: HR, api: Service):
    cid,_ = tenant(claims)
    run = await api.one(Run, company_id=cid, id=session_id)
    require(run.status=="COMPLETED", "Interview is incomplete", 409)
    data = await api.result(run)
    require(data["scorecard_id"], "Scorecard unavailable", 409)
    return ok(dict(data, final_recommendation=data["recommendation"], justification=data["summary"]))
