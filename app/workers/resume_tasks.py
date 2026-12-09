"""Background tasks for resume parsing and embedding generation.

These tasks run asynchronously via Celery when USE_CELERY=true.
When Celery is disabled, they fall back to synchronous execution.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

logger = logging.getLogger(__name__)


def _run_async(coro):
    """Run an async coroutine from a synchronous Celery task."""
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor() as pool:
                future = pool.submit(asyncio.run, coro)
                return future.result()
        else:
            return loop.run_until_complete(coro)
    except RuntimeError:
        return asyncio.run(coro)


try:
    from app.workers.celery_app import celery_app, CELERY_AVAILABLE

    if CELERY_AVAILABLE and celery_app is not None:

        @celery_app.task(
            bind=True,
            name="app.workers.resume_tasks.parse_resume",
            max_retries=3,
            default_retry_delay=30,
        )
        def parse_resume_task(self, resume_document_id: str, file_path: str, model: str | None = None):
            """Async background task: parse a resume and store extracted data."""
            logger.info("parse_resume_task started | doc_id=%s", resume_document_id)
            try:
                result = _run_async(_parse_resume_async(resume_document_id, file_path, model))
                logger.info("parse_resume_task completed | doc_id=%s", resume_document_id)
                return result
            except Exception as exc:
                logger.error("parse_resume_task failed | doc_id=%s | %s", resume_document_id, exc)
                raise self.retry(exc=exc)

        @celery_app.task(
            bind=True,
            name="app.workers.resume_tasks.generate_embedding",
            max_retries=3,
            default_retry_delay=15,
        )
        def generate_embedding_task(
            self,
            candidate_id: str,
            resume_text: str,
            candidate_name: str,
            skills: list[str],
            job_id: str | None = None,
        ):
            """Async background task: generate and store resume embedding in vector store."""
            logger.info("generate_embedding_task started | candidate=%s", candidate_id)
            try:
                result = _run_async(
                    _generate_embedding_async(candidate_id, resume_text, candidate_name, skills, job_id)
                )
                return result
            except Exception as exc:
                logger.error("generate_embedding_task failed | candidate=%s | %s", candidate_id, exc)
                raise self.retry(exc=exc)

        @celery_app.task(
            bind=True,
            name="app.workers.resume_tasks.batch_screen_candidates",
            max_retries=2,
            default_retry_delay=60,
        )
        def batch_screen_candidates_task(self, job_id: str, candidate_ids: list[str], model: str | None = None):
            """Screen a batch of candidates for a job asynchronously."""
            logger.info("batch_screen started | job=%s | count=%d", job_id, len(candidate_ids))
            try:
                result = _run_async(_batch_screen_async(job_id, candidate_ids, model))
                return result
            except Exception as exc:
                logger.error("batch_screen_task failed | job=%s | %s", job_id, exc)
                raise self.retry(exc=exc)

except ImportError:
    pass


# ---------------------------------------------------------------------------
# Async implementations (called by tasks OR directly in sync-fallback mode)
# ---------------------------------------------------------------------------

async def _parse_resume_async(
    resume_document_id: str,
    file_path: str,
    model: str | None = None,
) -> dict:
    """Core resume parsing logic (async)."""
    from app.agents.resume_parser import ResumeParserAgent
    from app.db.database import async_session_factory

    agent = ResumeParserAgent()
    parsed = await agent.parse_file(file_path, model=model)

    # Update DB record with parsed data
    async with async_session_factory() as db:
        from sqlalchemy import select, update
        from app.models.ai_recruitment import AIResumeDocument

        await db.execute(
            update(AIResumeDocument)
            .where(AIResumeDocument.id == uuid.UUID(resume_document_id))
            .values(
                parsed_data=parsed.to_dict(),
                raw_text=parsed.raw_text[:10000],
                parse_status="COMPLETED",
                ocr_engine_used=parsed.engine_used,
                candidate_name=parsed.name,
                candidate_email=parsed.email,
                years_experience=parsed.years_experience,
            )
        )
        await db.commit()

    logger.info("Resume %s parsed successfully (%d chars)", resume_document_id, len(parsed.raw_text))
    return {"status": "completed", "doc_id": resume_document_id}


async def _generate_embedding_async(
    candidate_id: str,
    resume_text: str,
    candidate_name: str,
    skills: list[str],
    job_id: str | None = None,
) -> dict:
    """Core embedding generation logic (async)."""
    from app.rag.hr_copilot_rag import HRCopilotRAG

    copilot = HRCopilotRAG()
    success = await copilot.index_candidate(
        candidate_id=candidate_id,
        candidate_name=candidate_name,
        resume_text=resume_text,
        skills=skills,
        job_id=job_id,
    )
    return {"status": "completed" if success else "failed", "candidate_id": candidate_id}


async def _batch_screen_async(
    job_id: str,
    candidate_ids: list[str],
    model: str | None = None,
) -> dict:
    """Batch screening implementation loading tenant-scoped candidates/resumes and running CandidateMatcherAgent."""
    logger.info("Starting batch screening for job %s with %d candidates", job_id, len(candidate_ids))
    success_count = 0
    failed_count = 0
    from sqlalchemy import desc, select
    from app.agents.candidate_matcher import CandidateMatcherAgent
    from app.db.database import AsyncSessionLocal
    from app.llm.client import get_llm_client
    from app.models.ai_recruitment import AIResumeDocument, AIScreeningResult, CandidateMatchScore
    from app.models.recruitment import Application, Candidate, Job

    job_uuid = uuid.UUID(str(job_id))
    app_uuids = [uuid.UUID(str(cid)) for cid in candidate_ids] if candidate_ids else []

    async with AsyncSessionLocal() as session:
        job = (
            await session.execute(
                select(Job).where(Job.id == job_uuid, Job.is_deleted == False)
            )
        ).scalar_one_or_none()
        if not job or not job.company_id:
            return {"status": "failed", "job_id": job_id, "error": "Job or tenant not found", "screened": 0}

        stmt = (
            select(Application, Candidate)
            .join(Candidate, Candidate.id == Application.candidate_id)
            .where(
                Application.job_id == job_uuid,
                Application.company_id == job.company_id,
                Candidate.company_id == job.company_id,
            )
        )
        if app_uuids:
            stmt = stmt.where(Application.id.in_(app_uuids))

        rows = (await session.execute(stmt)).all()
        jd_text = "\n".join(p for p in [job.title, job.job_description, job.requirements] if p)
        matcher = CandidateMatcherAgent(llm_client=get_llm_client())

        for application, cand in rows:
            try:
                doc = (
                    await session.execute(
                        select(AIResumeDocument)
                        .where(
                            AIResumeDocument.company_id == job.company_id,
                            AIResumeDocument.candidate_id == cand.id,
                        )
                        .order_by(desc(AIResumeDocument.created_at))
                        .limit(1)
                    )
                ).scalar_one_or_none()
                resume_text = (doc.raw_text or "").strip() if doc else ""
                if not resume_text:
                    resume_text = (cand.resume_text or "").strip()
                if not resume_text:
                    failed_count += 1
                    continue

                match_res = await matcher.match(resume_text=resume_text, jd_text=jd_text, model=model)
                if doc:
                    session.add(
                        CandidateMatchScore(
                            company_id=job.company_id,
                            resume_document_id=doc.id,
                            job_id=job.id,
                            candidate_id=cand.id,
                            overall_match_score=match_res.overall_match_score,
                            skill_match_score=match_res.skill_match_score,
                            experience_match_score=match_res.experience_match_score,
                            education_match_score=match_res.education_match_score,
                            domain_match_score=match_res.domain_match_score,
                            industry_match_score=match_res.industry_match_score,
                            location_match_score=match_res.location_match_score,
                            salary_match_score=match_res.salary_match_score,
                            availability_score=match_res.availability_score,
                            ai_confidence_score=match_res.ai_confidence_score,
                            matching_skills=match_res.matching_skills,
                            missing_skills=match_res.missing_skills,
                            extra_skills=match_res.extra_skills,
                            analysis_data=match_res.to_dict(),
                            recommendation=match_res.recommendation,
                            model_used=model,
                        )
                    )
                session.add(
                    AIScreeningResult(
                        company_id=job.company_id,
                        application_id=application.id,
                        job_id=job.id,
                        resume_document_id=doc.id if doc else None,
                        status="COMPLETED",
                        decision="SHORTLIST" if match_res.overall_match_score >= 0.75 else "REVIEW",
                        confidence=match_res.ai_confidence_score,
                        match_score=match_res.overall_match_score,
                        missing_skills=match_res.missing_skills,
                        hiring_recommendation=match_res.recommendation,
                        hr_notes=match_res.overall_explanation,
                        model_used=model or "default",
                    )
                )
                success_count += 1
            except Exception as exc:
                failed_count += 1
                logger.error("Error screening application %s: %s", application.id, exc)

        await session.commit()

    return {
        "status": "completed",
        "job_id": job_id,
        "total_requested": len(candidate_ids),
        "screened": success_count,
        "failed": failed_count,
    }


# ---------------------------------------------------------------------------
# Sync fallback dispatcher (used when USE_CELERY=false)
# ---------------------------------------------------------------------------

async def dispatch_parse_resume(
    resume_document_id: str,
    file_path: str,
    model: str | None = None,
) -> dict:
    """Dispatch resume parsing — uses Celery if available, sync otherwise."""
    from app.core.config import settings

    if settings.USE_CELERY:
        try:
            from app.workers.resume_tasks import parse_resume_task
            parse_resume_task.delay(resume_document_id, file_path, model)
            return {"status": "queued", "doc_id": resume_document_id}
        except Exception as exc:
            logger.warning("Celery dispatch failed, running synchronously: %s", exc)

    return await _parse_resume_async(resume_document_id, file_path, model)


async def dispatch_generate_embedding(
    candidate_id: str,
    resume_text: str,
    candidate_name: str,
    skills: list[str],
    job_id: str | None = None,
) -> dict:
    """Dispatch embedding generation — Celery or sync."""
    from app.core.config import settings

    if settings.USE_CELERY:
        try:
            from app.workers.resume_tasks import generate_embedding_task
            generate_embedding_task.delay(candidate_id, resume_text, candidate_name, skills, job_id)
            return {"status": "queued", "candidate_id": candidate_id}
        except Exception as exc:
            logger.warning("Celery dispatch failed, running synchronously: %s", exc)

    return await _generate_embedding_async(candidate_id, resume_text, candidate_name, skills, job_id)
