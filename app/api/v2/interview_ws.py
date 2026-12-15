"""One WebM clip per spoken answer. Commit only at an explicit end-of-turn event."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import uuid
from time import monotonic

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from app.api.v1.live_interviews import ConsentBody, DeviceBody
from app.core.config import settings
from app.core.rate_limiter import rate_limit_check
from app.db.database import AsyncSessionLocal
from app.services.ai_interview_service import AIInterviewService, require
from app.services.interview_engine import frontend_origin
from app.services.interview_media import MAX_VIDEO, speak

router = APIRouter(prefix="/interview-ws", tags=["AI Interview WebSocket"])
logger = logging.getLogger(__name__)


async def send_question(ws, view):
    q = view["current_question"]
    if not q:
        return
    await ws.send_json(dict(type="question_text", question_id=q["id"], question_type=q["type"],
                            text=q["text"], difficulty=q["difficulty"]))
    try:
        audio, fmt = await speak(settings,q["text"])
        await ws.send_json(dict(type="question_audio", question_id=q["id"], format=fmt,
                                audio_data=base64.b64encode(audio).decode("ascii")))
    except HTTPException as e:
        await ws.send_json(dict(type="audio_error",message=e.detail))


async def handle(ws, token, api):
    view = await api.state(token)
    require(view["interview_type"]=="VIDEO","Video invitation required",403)
    await ws.accept()
    await ws.send_json(dict(type="ready", **view))
    pending, buf = None, bytearray()
    start_time = monotonic()
    controls = 0
    while monotonic()-start_time < 7200:
        packet = await asyncio.wait_for(ws.receive(),timeout=300)
        if packet["type"]=="websocket.disconnect":
            return
        try:
            chunk = packet.get("bytes")
            if chunk is not None:
                require(pending is not None, "Send answer_begin first",409)
                if not chunk or len(buf)+len(chunk)>MAX_VIDEO:
                    await ws.close(code=1009)
                    return
                buf.extend(chunk)
                continue
            controls += 1
            if controls>300 or len(packet.get("text",""))>4096:
                await ws.close(code=1008)
                return
            msg = json.loads(packet["text"])
            require(isinstance(msg,dict), "Expected JSON object",422)
            kind = msg.get("type")
            if kind=="ping":
                await ws.send_json({"type":"pong"})
                continue
            if kind=="answer_cancel":
                pending, buf = None, bytearray()
                await ws.send_json({"type":"answer_cancelled"})
                continue
            if kind=="answer_end":
                require(pending is not None and buf, "Empty answer",422)
                qid, clip, pending, buf = pending, bytes(buf), None, bytearray()
                view = await api.answer(token,qid,"",video=clip)
                await ws.send_json(dict(type="transcription_final",question_id=str(qid),text=view.pop("transcript")))
                await ws.send_json(dict(type="answer_saved",question_id=str(qid),**view))
                if view["completed"]:
                    await ws.send_json(dict(type="session_completed", session_id=view["id"]))
                    await ws.close(code=1000)
                    return
                await send_question(ws,view)
                continue
            require(pending is None, "Finish the current answer first",409)
            if kind in ("device_check","consent"):
                accepted = (DeviceBody.model_validate(msg).passed() if kind=="device_check"
                            else ConsentBody.model_validate(msg).consent_given)
                view = await api.prepare(token,kind,accepted)
                await ws.send_json(dict(type=kind+"_result",success=True,**view))
            elif kind in ("start","reconnect"):
                view = await api.start(token)
                await ws.send_json(dict(type="session_started",**view))
                await send_question(ws,view)
            elif kind=="answer_begin":
                view = await api.state(token)
                q = view["current_question"]
                require(q and q["id"]==msg.get("question_id"), "Refresh the current question",409)
                pending = uuid.UUID(q["id"])
                await ws.send_json(dict(type="answer_ready",question_id=q["id"]))
            else:
                raise HTTPException(422,"Unknown interview event")
        except (ValueError,ValidationError,HTTPException) as exc:
            await api.db.rollback()
            if isinstance(exc,HTTPException) and exc.status_code in (403,404,410):
                await ws.close(code=1008)
                return
            await ws.send_json(dict(type="error",status=exc.status_code if isinstance(exc, HTTPException) else 422,
                                    message=exc.detail if isinstance(exc,HTTPException) else "Invalid event"))
    await ws.close(code=1000)


@router.websocket("/session/{token}")
async def interview_websocket(websocket: WebSocket, token: str):
    if websocket.headers.get("origin") != frontend_origin(settings):
        await websocket.close(code=1008)
        return
    try:
        await rate_limit_check("ai_interview_ws", websocket, limit=30, window_seconds=60)
        async with AsyncSessionLocal() as db:
            await handle(websocket,token,AIInterviewService(db))
    except WebSocketDisconnect:
        return
    except (HTTPException,asyncio.TimeoutError):
        await websocket.close(code=1008)
    except Exception as exc:
        logger.error("Interview connection closed (%s)",type(exc).__name__)
        await websocket.close(code=1011)
