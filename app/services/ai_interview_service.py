"""One interview state machine shared by candidate HTTP, voice socket and HR APIs."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import select

from app.core.config import settings
from app.llm.client import get_llm_client
from app.models.ai_interview import (
    AIInterviewSession as Run, AIInterviewQuestionInstance as Question,
    AIInterviewResponse as Answer, AIInterviewScorecard as Card,
)
from app.models.recruitment import (
    Application, ApplicationDocument, Candidate, Job, Interview, InterviewRound,
    InterviewInvitation as Invite, ScorecardSubmission,
)
from app.models.company import Company
from app.models.ai_recruitment import AIResumeDocument, RecruitmentAuditLog as Event
from app.models.interview_recording import InterviewRecording
from app.services.interview_engine import aggregate, clean, frontend_origin, generate, grade

log = logging.getLogger(__name__)


def now():
    return datetime.now(timezone.utc)


def digest(token):
    if not isinstance(token, str) or not 32 <= len(token) <= 160:
        raise HTTPException(404, "Invalid invitation")
    return "ai:" + hashlib.sha256(token.encode()).hexdigest()


def tenant(claims):
    try:
        return uuid.UUID(str(claims["company_id"])), uuid.UUID(str(claims["sub"]))
    except (KeyError, TypeError, ValueError):
        raise HTTPException(403, "Company membership is required") from None


def require(ok, message="Interview not found", code=404):
    if not ok:
        raise HTTPException(code, message)


def event(run, event_name, actor=None, **details):
    return Event(id=uuid.uuid4(), company_id=run.company_id, user_id=actor, entity_type="AI_INTERVIEW",
                 entity_id=str(run.id), action=event_name, after_state=details)


def public_question(q, total):
    return dict(id=str(q.id), text=q.question_text, question=q.question_text, question_text=q.question_text,
                category=q.question_type, type=q.question_type, difficulty=q.difficulty,
                question_number=q.order_index + 1, total_questions=total)


def public_state(b):
    run = b.run
    video = run.interview_type == "VIDEO"
    preparing = video and run.status == "SCHEDULED"
    notice = (
        f"I consent to recording my video answers, speech transcription ({settings.INTERVIEW_SPEECH_PROVIDER}), "
        f"AI-assisted evaluation and HR review. Recordings expire in {settings.INTERVIEW_RETENTION_DAYS} days."
        if video else "The hiring team reviews your text answers with AI assistance. No audio or video is recorded."
    )
    idx = run.current_question_index
    total = len(b.questions)
    current = None
    if run.status == "IN_PROGRESS":
        require(0 <= idx < total, "Inconsistent question index", 409)
        current = public_question(b.questions[idx], total)
    status = "NOT_STARTED" if run.status == "SCHEDULED" else run.status
    return dict(id=str(run.id), session_id=str(run.id), ai_session_id=str(run.id),
                invitation_id=str(b.inv.id), status=status, session_status=run.status,
                candidate_name=f"{b.app.first_name} {b.app.last_name}".strip(), first_name=b.app.first_name,
                job_title=b.job.title, company_name=b.company.name, round_name=b.round.round_name,
                interview_type=run.interview_type, total_questions=total, current_question_index=idx,
                answered_count=idx, estimated_duration_minutes=total*3,
                current_question=current, next_question=current, completed=status=="COMPLETED",
                requires_device_check=preparing and not b.inv.device_check_completed,
                requires_consent=preparing and not b.inv.consent_given,
                consent_given=b.inv.consent_given, expires_at=b.inv.expires_at.isoformat(), consent_text=notice)


class AIInterviewService:
    def __init__(self, db):
        self.db = db

    async def one(self, model, *, lock=False, optional=False, **where):
        stmt = select(model).filter_by(**where).execution_options(populate_existing=True)
        if lock:
            stmt = stmt.with_for_update()
        rows = (await self.db.scalars(stmt.limit(2))).all()
        if len(rows) > 1:
            raise HTTPException(409, "Ambiguous interview records. Please contact HR.")
        if not rows and not optional:
            raise HTTPException(404, "Interview not found")
        return rows[0] if rows else None

    async def many(self, model, **where):
        return list((await self.db.scalars(select(model).filter_by(**where)
                                          .execution_options(populate_existing=True))).all())

    async def resume(self, app):
        doc = await self.db.scalar(select(AIResumeDocument).filter_by(
            company_id=app.company_id, application_id=app.id, candidate_id=app.candidate_id,
            parse_status="COMPLETED").order_by(AIResumeDocument.created_at.desc()).limit(1))
        if doc and len((doc.raw_text or "").strip()) >= 30:
            return doc.raw_text
        # Screening can still be running. Only read the file attached to this application.
        f = await self.db.scalar(select(ApplicationDocument).filter_by(
            application_id=app.id, document_type="RESUME").order_by(ApplicationDocument.uploaded_at.desc()).limit(1))
        require(f, "Attach a resume to the application first", 422)
        path = Path(f.file_path).resolve()
        require(path.is_relative_to(Path(settings.UPLOAD_DIR).resolve()) and path.is_file()
                and path.stat().st_size <= 5*1024*1024, "Application resume unavailable", 422)
        from app.agents.resume_parser import ResumeParserAgent
        read = {".pdf": ResumeParserAgent._extract_pdf, ".docx": ResumeParserAgent._extract_docx}.get(path.suffix.lower())
        require(read, "Upload a text PDF or DOCX for this interview", 422)
        return await asyncio.to_thread(read, str(path))

    async def ensure_no_active_invite(self, cid, application_id):
        active = await self.db.scalar(select(Invite.id).join(Interview, Interview.id==Invite.interview_id).where(
            Interview.application_id==application_id, Interview.company_id==cid, Invite.company_id==cid,
            Invite.token.like("ai:%"), Invite.expires_at > now(), Invite.status.in_(["SENT","OPENED","STARTED"])))
        require(not active, "A live invitation already exists. Revoke it before inviting again.", 409)

    async def invite(self, claims, application_id, mode="TEXT", existing_round=None):
        cid, actor = tenant(claims)
        from app.services.entitlement_service import assert_ai_quota, increment_ai_usage
        await assert_ai_quota(self.db, cid, category="ai_interview")
        base = frontend_origin(settings)
        if mode=="VIDEO":
            from app.services.interview_media import check_config
            check_config(settings)
        app = await self.one(Application, id=application_id, company_id=cid)
        job = await self.one(Job, id=app.job_id, company_id=cid, is_deleted=False)
        await self.one(Candidate, id=app.candidate_id, company_id=cid)
        require(app.status not in {"HIRED","REJECTED","WITHDRAWN","EMPLOYEE_CREATED"}, "Application closed", 409)
        # Avoid spending model time on duplicates. Repeat under the application lock below.
        await self.ensure_no_active_invite(cid, application_id)
        resume = await self.resume(app)
        candidate_id, job_id, mail, name, title = app.candidate_id, job.id, app.email, app.first_name, job.title
        jd = " ".join([job.job_description or "", job.requirements or "", job.responsibilities or ""])
        await self.db.commit()  # Release the connection before model inference.
        items = await generate(get_llm_client(), title, jd, resume, settings.INTERVIEW_LANGUAGE, compact=True)
        app = await self.one(Application, lock=True, id=application_id, company_id=cid,
                             candidate_id=candidate_id, job_id=job_id, email=mail)
        require(app.status not in {"HIRED","REJECTED","WITHDRAWN","EMPLOYEE_CREATED"}, "Application closed", 409)
        await self.ensure_no_active_invite(cid, application_id)
        if existing_round:
            rnd = await self.one(InterviewRound, id=existing_round, lock=True)
            parent = await self.one(Interview, id=rnd.interview_id, application_id=app.id, company_id=cid)
            require(rnd.status=="PENDING" and not await self.one(Run, optional=True, interview_round_id=rnd.id),
                    "This round is already in use", 409)
        else:
            parent = Interview(id=uuid.uuid4(), company_id=cid, application_id=app.id, status="SCHEDULED",
                               current_round_index=0)
            self.db.add(parent)
            await self.db.flush()
            rnd = InterviewRound(id=uuid.uuid4(), interview_id=parent.id, round_name="AI interview",
                                 round_order=0, status="PENDING")
            self.db.add(rnd)
            await self.db.flush()
        raw = secrets.token_urlsafe(32)
        inv = Invite(id=uuid.uuid4(), company_id=cid, interview_id=parent.id, round_id=rnd.id,
                     candidate_id=candidate_id, token=digest(raw), status="SENT", expires_at=now()+timedelta(days=7))
        run = Run(id=uuid.uuid4(), company_id=cid, candidate_id=candidate_id, job_id=job_id,
                  interview_round_id=rnd.id, interview_type=mode, current_question_index=0, status="SCHEDULED")
        self.db.add_all([inv, run])
        await self.db.flush()
        for idx, data in enumerate(items):
            self.db.add(Question(id=uuid.uuid4(), interview_session_id=run.id, order_index=idx, **data))
        self.db.add(event(run, "INVITED", actor, mode=mode, previous_status=app.status))
        app.status = "INTERVIEW_SCHEDULED"
        await increment_ai_usage(self.db, cid, delta=1, category="ai_interview")
        result = dict(session_id=str(run.id), status=run.status, interview_type=mode,
                      questions_count=len(items), invite_url=f"{base}/ai-interview/{raw}", email_sent=False)
        await self.db.commit()
        if settings.is_production or settings.INTERVIEW_SEND_LOCAL_EMAIL:
            from app.services.email_service import send_email
            from html import escape
            try:
                result["email_sent"] = bool(await send_email(mail, "Interview invitation",
                    f'<p>Hello {escape(name)},</p><p>You are invited to an AI-assisted interview for '
                    f'{escape(title)}. Your private link expires in seven days.</p>'
                    f'<p><a href="{escape(result["invite_url"])}">{escape(result["invite_url"])}</a></p>'))
            except Exception as exc:
                log.warning("Interview email delivery failed (%s)", type(exc).__name__)
        if not result["email_sent"]:
            result["delivery"] = "COPY_LINK"
        return result

    async def load(self, token, sid=None, *, lock=False):
        inv = await self.one(Invite, token=digest(token), lock=lock)
        require(inv.expires_at > now(), "Invitation expired", 410)
        require(inv.status in {"SENT","OPENED","STARTED","COMPLETED","HUMAN_REQUESTED"}, "Invitation closed", 410)
        require(inv.round_id and inv.company_id)
        parent = await self.one(Interview, id=inv.interview_id, company_id=inv.company_id)
        rnd = await self.one(InterviewRound, id=inv.round_id, interview_id=parent.id)
        app = await self.one(Application, id=parent.application_id, company_id=inv.company_id,
                             candidate_id=inv.candidate_id)
        await self.one(Candidate, id=inv.candidate_id, company_id=inv.company_id)
        job = await self.one(Job, id=app.job_id, company_id=inv.company_id)
        company = await self.one(Company, id=inv.company_id)
        run = await self.one(Run, lock=lock, interview_round_id=rnd.id, company_id=inv.company_id,
                             candidate_id=inv.candidate_id, job_id=job.id)
        require(sid is None or run.id==sid)
        if inv.status not in {"COMPLETED","HUMAN_REQUESTED"}:
            require(not job.is_deleted and app.status not in {"REJECTED","WITHDRAWN","HIRED","EMPLOYEE_CREATED"}
                    and parent.status not in {"CANCELLED","COMPLETED"} and rnd.status not in {"REJECTED","CANCELLED"},
                    "Interview closed", 410)
        qs = sorted(await self.many(Question, interview_session_id=run.id), key=lambda q:q.order_index)
        require(qs and [q.order_index for q in qs]==list(range(len(qs))), "Invalid question set", 409)
        return SimpleNamespace(inv=inv, parent=parent, round=rnd, app=app, job=job, run=run, company=company, questions=qs)

    async def state(self, token, sid=None):
        state = public_state(await self.load(token, sid))
        await self.db.commit()
        return state

    async def prepare(self, token, action, accepted, sid=None):
        b = await self.load(token, sid, lock=True)
        require(b.run.status == "SCHEDULED", "Preparation is closed", 409)
        video = b.run.interview_type == "VIDEO"
        if action == "device_check":
            require(video, "Text interviews do not require devices", 409)
            require(accepted, "Camera and microphone checks must pass", 422)
            b.inv.device_check_completed = True
        else:
            require(action == "consent" and accepted, "Explicit consent required", 422)
            require(not video or b.inv.device_check_completed, "Check camera and microphone first", 409)
            if not b.inv.consent_given:
                b.inv.consent_given, b.inv.consent_at = True, now()
                if video:
                    self.db.add(event(b.run, "MEDIA_CONSENT", version="video-v1",
                                      speech=settings.INTERVIEW_SPEECH_PROVIDER,
                                      retention_days=settings.INTERVIEW_RETENTION_DAYS))
                else:
                    self.db.add(event(b.run, "TEXT_CONSENT", version="text-v1"))
        view = public_state(b)
        await self.db.commit()
        return view

    async def start(self, token, sid=None):
        b = await self.load(token, sid, lock=True)
        require(b.run.status in {"SCHEDULED","IN_PROGRESS"}, "Session is closed", 409)
        if b.run.status=="IN_PROGRESS":
            require(b.inv.status=="STARTED", "Session closed",409)
        if b.run.interview_type=="VIDEO":
            require(b.inv.device_check_completed and b.inv.consent_given and b.inv.consent_at,
                    "Check devices and give recording consent first", 409)
            from app.services.interview_media import check_config
            check_config(settings)
        if b.run.status=="SCHEDULED":
            b.inv.status, b.inv.started_at = "STARTED", now()
            b.run.status = b.parent.status = b.round.status = "IN_PROGRESS"
            self.db.add(event(b.run, "STARTED", mode=b.run.interview_type))
        view = public_state(b)
        view["first_question"] = view["current_question"]
        await self.db.commit()
        return view

    async def revoke(self, claims, sid):
        cid, actor = tenant(claims)
        run = await self.one(Run, id=sid, company_id=cid)
        inv = await self.one(Invite, lock=True, company_id=cid, candidate_id=run.candidate_id,
                             round_id=run.interview_round_id)
        run = await self.one(Run, lock=True, id=sid, company_id=cid)
        require(run.status in {"SCHEDULED", "IN_PROGRESS"}, "Cannot revoke a closed session", 409)
        parent = await self.one(Interview, id=inv.interview_id, company_id=cid, lock=True)
        app = await self.one(Application, id=parent.application_id, candidate_id=run.candidate_id,
                             job_id=run.job_id, company_id=cid, lock=True)
        rnd = await self.one(InterviewRound, lock=True, id=inv.round_id, interview_id=parent.id)
        run.status = inv.status = rnd.status = "CANCELLED"
        remaining = (await self.db.scalars(select(InterviewRound).where(
            InterviewRound.interview_id == parent.id, InterviewRound.id != rnd.id,
            InterviewRound.status.in_(["PENDING", "SCHEDULED", "IN_PROGRESS", "HOLD", "REVIEW"])
        ).order_by(InterviewRound.round_order))).all()
        if parent.status in {"SCHEDULED", "IN_PROGRESS"}:
            if remaining:
                current = next((r for r in remaining if r.status == "IN_PROGRESS"), remaining[0])
                parent.current_round_index = current.round_order
                parent.status = "SCHEDULED" if current.status in {"PENDING", "SCHEDULED"} else current.status
            else:
                parent.status = "CANCELLED"
        if parent.status == "CANCELLED" and app.status == "INTERVIEW_SCHEDULED":
            other = await self.db.scalar(select(Interview.id).where(
                Interview.company_id == cid, Interview.application_id == app.id, Interview.id != parent.id,
                Interview.status.in_(["SCHEDULED", "IN_PROGRESS", "REVIEW", "HOLD"])).limit(1))
            if not other:
                invited = await self.one(Event, company_id=cid, entity_type="AI_INTERVIEW",
                                         entity_id=str(sid), action="INVITED", optional=True)
                prior = (invited.after_state or {}).get("previous_status") if invited else None
                app.status = prior if prior and prior != "INTERVIEW_SCHEDULED" else "APPLIED"
        self.db.add(event(run, "REVOKED", actor, application_status=app.status))
        await self.db.commit()
        return {"status": "CANCELLED"}

    async def request_human(self, token, reason):
        b = await self.load(token, lock=True)
        require(b.run.status in {"SCHEDULED","IN_PROGRESS","HUMAN_REQUESTED"}, "Session closed", 409)
        if b.run.status!="HUMAN_REQUESTED":
            b.inv.status = b.run.status = "HUMAN_REQUESTED"
            b.round.status = "HOLD"
            self.db.add(event(b.run, "HUMAN_REQUESTED", reason=clean(reason, 750)))
        await self.db.commit()
        return {"success":True, "status":"HUMAN_REQUESTED"}

    async def alert(self, token, sid, kind):
        b = await self.load(token, sid, lock=True)
        require(b.run.status=="IN_PROGRESS", "Session closed", 409)
        prior = await self.many(Event, company_id=b.run.company_id, entity_id=str(b.run.id),
                                entity_type="AI_INTERVIEW", action="CLIENT_ALERT")
        require(len(prior)<50, "Alert limit reached", 429)
        self.db.add(event(b.run, "CLIENT_ALERT", kind=kind))
        await self.db.commit()
        return {"session_id":str(b.run.id)}

    @staticmethod
    def check_turn(b, qid, media):
        require(b.run.status=="IN_PROGRESS" and b.inv.status=="STARTED", "Session is not active", 409)
        require((b.run.interview_type=="VIDEO")==media, "Wrong answer channel for this session", 409)
        if media:
            require(b.inv.device_check_completed and b.inv.consent_given and b.inv.consent_at,
                    "Device check and recording consent required", 409)
        idx = b.run.current_question_index
        require(0 <= idx < len(b.questions) and b.questions[idx].id==qid, "Question already answered or out of sequence", 409)
        return b.questions[idx]

    async def answer(self, token, qid, text, duration=0, sid=None, video=None):
        b = await self.load(token, sid)
        q = self.check_turn(b, qid, video is not None)
        follow = q.question_type!="FOLLOW_UP" and sum(x.question_type=="FOLLOW_UP" for x in b.questions)<2
        await self.db.commit()
        if video is not None:
            from app.services.interview_media import transcribe
            text, duration = await transcribe(settings, video)
        text = text.strip()
        require(0 < len(text) <= 12000 and "\x00" not in text, "Please submit a clear answer of up to 12000 characters", 422)
        evaluation = await grade(get_llm_client(), b.job.title, q, text, follow, settings.INTERVIEW_LANGUAGE)
        # Model and speech work runs outside the transaction. Serialize and recheck before writing.
        b = await self.load(token, sid, lock=True)
        q = self.check_turn(b, qid, video is not None)
        run = b.run
        answers = await self.many(Answer, interview_session_id=run.id)
        require(len(answers)==run.current_question_index and all(a.question_id!=qid for a in answers),
                "Answer already received. Refresh the session.", 409)
        status = "COMPLETED" if evaluation.score is not None else "REVIEW_REQUIRED"
        row = Answer(id=uuid.uuid4(), interview_session_id=run.id, question_id=q.id, candidate_response=text,
                     duration_seconds=duration, score=evaluation.score if evaluation.score is not None else 0,
                     evaluation_feedback=evaluation.feedback, communication_analysis={"evaluation_status":status, "evidence":evaluation.evidence})
        self.db.add(row)
        answers.append(row)
        run.current_question_index += 1
        if evaluation.follow_up and evaluation.follow_up.casefold() not in {x.question_text.casefold() for x in b.questions}:
            idx = run.current_question_index
            for other in b.questions[idx:]:
                other.order_index += 1
            extra = Question(id=uuid.uuid4(), interview_session_id=run.id, order_index=idx, question_type="FOLLOW_UP",
                             question_text=evaluation.follow_up, difficulty=q.difficulty, expected_answer=q.expected_answer)
            self.db.add(extra)
            b.questions.insert(idx, extra)
        if run.current_question_index==len(b.questions):
            run.status = b.inv.status = "COMPLETED"
            b.inv.completed_at = b.round.conducted_at = now()
            b.round.status = "REVIEW"
            b.parent.status = "REVIEW"
            score, summary = aggregate(answers)
            self.db.add(Card(id=uuid.uuid4(), interview_session_id=run.id, final_hiring_recommendation="REVIEW_REQUIRED",
                             overall_justification=summary, communication_summary={"overall_score":score}))
            self.db.add(event(run, "COMPLETED", answers=len(answers)))
        result = public_state(b)
        if video is not None:
            from app.services.interview_media import save_video
            await save_video(self.db, settings, b, qid, video, duration)
            result["transcript"] = text
        try:
            await self.db.commit()
        except Exception:
            if video is not None:
                # A failed commit may have reached the database. Do not remove a possibly committed recording.
                log.error("Verify recording after ambiguous commit for session %s", run.id)
            raise
        return result

    async def batch_results(self, runs, *, at=None):
        if not runs:
            return []
        cid = runs[0].company_id
        require(cid and all(r.company_id==cid for r in runs))
        ids = [r.id for r in runs]
        async def fetch(model, condition, **scope):
            return (await self.db.scalars(select(model).where(condition).filter_by(**scope))).all()

        round_ids = [r.interview_round_id for r in runs]
        at = at or now()
        expired = set(await self.db.scalars(select(Invite.round_id).where(
            Invite.round_id.in_(round_ids), Invite.company_id == cid, Invite.token.like("ai:%"), Invite.expires_at <= at)))
        rounds = {x.id:x for x in await fetch(InterviewRound, InterviewRound.id.in_(round_ids))}
        parents = {x.id:x for x in await fetch(Interview, Interview.id.in_(
            [r.interview_id for r in rounds.values()]), company_id=cid)}
        apps = {x.id:x for x in await fetch(Application, Application.id.in_(
            [iv.application_id for iv in parents.values()]), company_id=cid)}
        jobs = {x.id:x for x in await fetch(Job, Job.id.in_([r.job_id for r in runs]), company_id=cid)}
        cards = {x.interview_session_id:x for x in await fetch(Card, Card.interview_session_id.in_(ids))}
        questions = await fetch(Question, Question.interview_session_id.in_(ids))
        replies = await fetch(Answer, Answer.interview_session_id.in_(ids))
        events = await fetch(Event, Event.entity_id.in_([str(i) for i in ids]),company_id=cid,entity_type="AI_INTERVIEW")
        videos = await fetch(InterviewRecording, InterviewRecording.session_id.in_(ids),company_id=cid,
                             status="COMPLETED",storage_provider="local",gdpr_deletion_requested=False)
        results = []
        for run in runs:
            rnd = rounds.get(run.interview_round_id)
            parent = parents.get(rnd.interview_id) if rnd else None
            app = apps.get(parent.application_id) if parent else None
            job = jobs.get(run.job_id)
            require(app and job and app.candidate_id==run.candidate_id and app.job_id==job.id)
            qs = sorted((q for q in questions if q.interview_session_id==run.id),key=lambda q:q.order_index)
            answers = {a.question_id:a for a in replies if a.interview_session_id==run.id}
            logs = [x for x in events if x.entity_id==str(run.id)]
            clips = [v for v in videos if v.session_id==run.id]
            item = self.format_result(run,app,job,cards.get(run.id),qs,answers,logs,clips)
            if run.status in {"SCHEDULED", "IN_PROGRESS"} and rnd.id in expired:
                item["status"] = "EXPIRED"
            results.append(item)
        return results

    async def result(self, run):
        return (await self.batch_results([run]))[0]

    @staticmethod
    def format_result(run, app, job, card, qs, answers, logs, clips):
        decision = next((x for x in logs if x.action=="HR_DECISION"), None)
        request = next((x for x in logs if x.action=="HUMAN_REQUESTED"), None)
        flags = [x.after_state["kind"] for x in logs if x.action=="CLIENT_ALERT"]
        transcript = []
        for q in qs:
            if q.id in answers:
                a = answers[q.id]
                reviewed = (a.communication_analysis or {}).get("evaluation_status")=="COMPLETED"
                transcript.append(dict(question_id=str(q.id), question=q.question_text, answer=a.candidate_response,
                                       category=q.question_type, score=a.score if reviewed else None,
                                       evidence=(a.communication_analysis or {}).get("evidence") if reviewed else None,
                                       feedback=a.evaluation_feedback, timestamp=a.created_at.isoformat()))
        score = (card.communication_summary or {}).get("overall_score") if card else None
        return dict(id=str(run.id), application_id=str(app.id), candidate_id=str(app.candidate_id),
                    candidate_name=f"{app.first_name} {app.last_name}".strip(), job_title=job.title, job_id=str(job.id),
                    status=run.status, interview_type=run.interview_type, overall_score=score, match_score=score,
                    summary=card.overall_justification if card else None, transcript=transcript,
                    scorecard_id=str(card.id) if card else None, recommendation=card.final_hiring_recommendation if card else None,
                    completed_at=card.created_at.isoformat() if card else None,
                    integrity_signals=dict(flags=flags, tab_switches=flags.count("TAB_SWITCH")) if flags else None,
                    human_request=request.after_state if request else None,
                    human_decision=decision.after_state["action"] if decision else None,
                    human_decision_reason=decision.after_state["reason"] if decision else None,
                    human_decision_by=str(decision.user_id) if decision else None,
                    human_decided_at=decision.created_at.isoformat() if decision else None,
                    recordings=[dict(id=str(v.id), question_id=Path(v.storage_key).stem,
                                     url=f"/api/v1/ai-interview/recordings/{v.id}") for v in clips
                                if v.expires_at and v.expires_at > now()])

    async def decision(self, claims, sid, action, reason):
        cid, actor = tenant(claims)
        run = await self.one(Run, company_id=cid, id=sid, lock=True)
        require(run.status=="COMPLETED", "Complete the interview before deciding", 409)
        card = await self.one(Card, interview_session_id=run.id, lock=True)
        prior = await self.one(Event, entity_type="AI_INTERVIEW", entity_id=str(sid), company_id=cid,
                               action="HR_DECISION", optional=True)
        if prior:
            require(prior.after_state["action"]==action, "Already reviewed", 409)
            return await self.result(run)
        rnd = await self.one(InterviewRound, id=run.interview_round_id)
        parent = await self.one(Interview, id=rnd.interview_id, company_id=cid)
        app = await self.one(Application, id=parent.application_id, company_id=cid, candidate_id=run.candidate_id,
                             job_id=run.job_id, lock=True)
        require(app.status=="INTERVIEW_SCHEDULED", "Application status changed. Review the application.", 409)
        positive = action=="SHORTLIST"
        app.status = "SHORTLISTED" if positive else "REJECTED"
        rnd.status, parent.status = ("PASSED" if positive else "REJECTED"), "COMPLETED"
        sub = ScorecardSubmission(id=uuid.uuid4(), interview_round_id=rnd.id, submitted_by=actor,
                                  scores={"AI_percent":(card.communication_summary or {}).get("overall_score")},
                                  overall_recommendation="HIRE" if positive else "REJECT", feedback_notes=reason)
        self.db.add_all([sub, event(run,"HR_DECISION",actor, action=action, reason=reason)])
        await self.db.flush()
        card.scorecard_submission_id = sub.id
        await self.db.commit()
        return await self.result(run)
