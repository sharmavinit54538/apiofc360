"""Local-only backend preflight. No HR writes. Optional synthetic model and speech probes."""
import argparse
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.chdir(ROOT)


stage = "startup"


def progress(label):
    global stage
    stage = label
    print("CHECK", stage, flush=True)


async def verify(args):
    progress("local settings and loopback safety checks")
    from app.core.config import settings as cfg
    if (cfg.is_production or cfg.ENVIRONMENT.lower() not in {"test","dev","development","local"}
            or urlsplit(str(cfg.DATABASE_URL)).hostname not in {"localhost","127.0.0.1","::1"}):
        raise RuntimeError("Use a loopback development database and local environment for this check.")
    if cfg.INTERVIEW_SEND_LOCAL_EMAIL:
        raise RuntimeError("Disable local mail before testing.")
    if args.model and urlsplit(cfg.OLLAMA_BASE_URL).hostname not in {"localhost","127.0.0.1","::1"}:
        raise RuntimeError("This check requires loopback Ollama.")
    if args.video:
        progress("local video prerequisites")
        import importlib.util
        import shutil
        if cfg.INTERVIEW_SPEECH_PROVIDER == "local":
            checks = {
                "FFmpeg on PATH": bool(shutil.which("ffmpeg")),
                "faster-whisper package": importlib.util.find_spec("faster_whisper") is not None,
                "INTERVIEW_WHISPER_DIR with model.bin": bool(cfg.INTERVIEW_WHISPER_DIR)
                    and (Path(cfg.INTERVIEW_WHISPER_DIR) / "model.bin").is_file(),
                "espeak-ng or Windows PowerShell executable": bool(shutil.which("espeak-ng")
                    or (os.name == "nt" and shutil.which("powershell.exe"))),
            }
            for item, ready in checks.items():
                print("FOUND" if ready else "MISSING", item, flush=True)
        else:
            print("Video test requires INTERVIEW_SPEECH_PROVIDER=local", flush=True)
    progress("backend imports, ORM and API routes")
    from app.services.interview_engine import frontend_origin
    from sqlalchemy import select
    from sqlalchemy.orm import configure_mappers
    from app.db.database import AsyncSessionLocal
    from app.api.v1.live_interviews import router
    from app.api.v2.interview_ws import router as socket_router
    from app.api.v1.router import v1_router
    from app.api.v2.router import v2_router
    from app.services.ai_interview_service import (Application,ApplicationDocument,Job,Candidate,Run,Question,
        Card,Answer,Event,Invite,Interview,InterviewRound,Company,ScorecardSubmission,AIResumeDocument)
    from app.models.interview_recording import InterviewRecording,RecordingAccessLog
    from app.models.recruitment import InterviewSchedule
    from fastapi import FastAPI
    configure_mappers()
    app=FastAPI()
    app.include_router(v1_router)
    app.include_router(v2_router)
    paths=app.openapi()["paths"]
    for endpoint in router.routes:
        if "/api/v1"+endpoint.path not in paths:
            raise RuntimeError("Missing route "+endpoint.path)
    if not any(r.path=="/interview-ws/session/{token}" for r in socket_router.routes if hasattr(r,"path")):
        raise RuntimeError("WebSocket route missing")
    print("PASS router import, ORM mapping and API schema. Frontend origin",frontend_origin(cfg))
    progress("PostgreSQL connection and interview columns")
    async with AsyncSessionLocal() as db:
        for table in (Company,Job,Candidate,Application,ApplicationDocument,AIResumeDocument,Interview,InterviewRound,
                      InterviewSchedule,Invite,Run,Question,Answer,Card,Event,ScorecardSubmission,InterviewRecording,RecordingAccessLog):
            await db.execute(select(table).limit(0))
        await db.rollback()
    print("PASS mapped PostgreSQL tables and columns (no row writes)")
    if args.model:
        from app.llm.client import get_llm_client
        from app.services.interview_engine import generate,grade
        from types import SimpleNamespace
        progress("Ollama question generation")
        client=get_llm_client()
        questions=await generate(client,"Frontend Developer","Build responsive accessible applications with React.",
            "Implemented keyboard navigation and virtualized rendering in a React inventory dashboard.",cfg.INTERVIEW_LANGUAGE, compact=True)
        print("PASS",len(questions),"distinct synthetic interview questions",flush=True)
        for index, question in enumerate(questions, 1):
            print("Q"+str(index), question["question_text"], flush=True)
        progress("Ollama answer grading")
        sample=await grade(client,"Frontend Developer",SimpleNamespace(
            question_text="How did you test keyboard navigation?",
            expected_answer="keyboard interaction, focus management, screen readers"),
            "I implemented keyboard navigation with focus management and tested it with screen readers.",True,"en")
        if sample.score is None:
            raise RuntimeError("Ollama grading failed")
        print("PASS synthetic scoring",sample.score,"/ 10. Review the five questions for relevance.",flush=True)
    if args.video:
        progress("local voice configuration")
        from app.services.interview_media import private_path, speak, transcribe
        if cfg.INTERVIEW_SPEECH_PROVIDER!="local":
            raise RuntimeError("Video preflight supports local speech only.")
        import subprocess
        directory=private_path(cfg,".probe").parent
        directory.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            progress("speech synthesis")
            phrase = ("कृपया बताइए कि आपने डैशबोर्ड की जाँच कैसे की।" if cfg.INTERVIEW_LANGUAGE == "hi"
                      else "Please explain how you tested the inventory dashboard.")
            audio,fmt=await speak(cfg,phrase)
            path=Path(tmp)/"voice.wav"
            path.write_bytes(audio)
            progress("FFmpeg WebM encoding")
            video=subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=c=teal:s=160x120:r=10",
                "-i",str(path),"-c:v","libvpx","-c:a","libopus","-shortest","-t","20","-f","webm","pipe:1"],
                timeout=40,check=True,stdout=subprocess.PIPE).stdout
            progress("WebM decoding and local Whisper transcription")
            text,duration=await transcribe(cfg,video)
            print("PASS generated speech, synthetic video decode and local transcription.",duration,"seconds.",text[:120])
    if args.application:
        progress("interactive interview trial")
        import uuid
        from sqlalchemy.ext.asyncio import AsyncSession
        from app.db.database import engine
        from app.models.user import User
        from app.services.ai_interview_service import AIInterviewService
        from app.core.rbac import require_tenant_admin
        if not args.model or not args.reviewer:
            raise RuntimeError("Supply --model --reviewer and --application together.")
        async with engine.connect() as conn:
            outer=await conn.begin()
            try:
                async with AsyncSession(bind=conn,join_transaction_mode="create_savepoint",
                                        expire_on_commit=False,autoflush=False) as db:
                    api=AIInterviewService(db)
                    actor=await api.one(User,id=uuid.UUID(args.reviewer),is_active=True)
                    claims=dict(company_id=str(actor.company_id),sub=str(actor.id),role=getattr(actor.role,"value",actor.role))
                    require_tenant_admin(claims)
                    info=await api.invite(claims,uuid.UUID(args.application),"TEXT")
                    token=info["invite_url"].rsplit("/",1)[-1]
                    view=await api.start(token)
                    while view["current_question"]:
                        q=view["current_question"]
                        print(f"Question {q['question_number']} of {q['total_questions']}",q["text"])
                        answer=input("Answer (blank stops and rolls back): ").strip()
                        if not answer:
                            raise RuntimeError("Trial cancelled")
                        view=await api.answer(token,uuid.UUID(q["id"]),answer)
                    run=await api.one(Run,id=uuid.UUID(info["session_id"]),company_id=actor.company_id)
                    report=await api.result(run)
                    if not report["scorecard_id"] or len(report["transcript"])!=view["answered_count"]:
                        raise RuntimeError("Incomplete scorecard or transcript")
                    print("Transcript rows",len(report["transcript"]),report["summary"])
                    if report["overall_score"] is None:
                        raise RuntimeError("One or more evaluations require manual review")
                    print("PASS interactive text interview and HR report")
            finally:
                await outer.rollback()
                print("Rolled back the local trial transaction.")
    print("Preflight finished. This does not certify a live browser call.")


if __name__=="__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    parser=argparse.ArgumentParser()
    parser.add_argument("--application")
    parser.add_argument("--reviewer")
    parser.add_argument("--model",action="store_true")
    parser.add_argument("--video",action="store_true")
    try:
        asyncio.run(verify(parser.parse_args()))
    except Exception as exc:
        detail = "Check the local configuration and dependency logs."
        if isinstance(exc,(RuntimeError,ImportError)):
            detail = str(exc)[:220]
        elif hasattr(exc, "detail") and isinstance(exc.detail, str):
            detail = exc.detail[:220]
        elif hasattr(exc, "errors"):
            detail = "Check validation fields: " + ", ".join(str(x["loc"]) for x in exc.errors())
        print("BLOCKED", stage, "-", type(exc).__name__, detail, file=sys.stderr, flush=True)
        sys.exit(1)
