"""AI Hub — Recruiter (/api/v1/ai-hub/recruiter/*)."""

from __future__ import annotations

from typing import Annotated, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.candidate_matcher import CandidateMatcherAgent
from app.core.exceptions import AppException, LLMUnavailableError
from app.core.rbac import (
    reject_super_admin_operational_access,
    require_recruitment_reader,
    require_recruitment_writer,
)
from app.db.database import get_db_session
from app.llm.client import get_llm_client
from app.llm.response_parser import ResponseParser
from app.models.ai_recruitment import AIResumeDocument
from app.models.recruitment import Candidate, Job
from app.schemas.ai_hub.recruiter import (
    GenerateQuestionsRequest,
    GenerateQuestionsResponse,
    InterviewQuestionCategory,
    MatchCandidatesRequest,
    MatchCandidatesResponse,
    MatchedCandidateItem,
    RecruiterOverview,
    ScreenResumesRequest,
    ScreenResumesResponse,
    ScreenedResumeItem,
)
from app.schemas.auth import APIResponse
from app.services.ai_recruiter_service import AIRecruiterService

router = APIRouter(prefix="/ai-hub/recruiter", tags=["AI Hub - Recruiter"])


async def get_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AIRecruiterService:
    return AIRecruiterService(session=session)


def _require_tenant_company_id(claims: dict) -> uuid.UUID:
    reject_super_admin_operational_access(claims)
    raw = claims.get("company_id") if isinstance(claims, dict) else None
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant company context is required for recruiter operations.",
        )
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid company identifier in token claims.",
        ) from exc


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[RecruiterOverview],
    summary="Recruiter Overview",
)
async def get_overview(
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    service: Annotated[AIRecruiterService, Depends(get_service)],
) -> APIResponse[RecruiterOverview]:
    """Retrieve recruitment pipeline metrics, active candidates count, and average match scores."""
    company_id = _require_tenant_company_id(claims)
    dash = await service.get_dashboard(company_id=company_id)

    data = RecruiterOverview(
        openJobsCount=int(dash.total_jobs),
        activeCandidatesCount=int(dash.total_candidates),
        averageMatchScore=float(dash.avg_match_score),
        timeToHireDays=int(dash.time_to_hire_days),
        offerAcceptanceRate=float(dash.offer_acceptance_rate),
        pipelineHealth=dash.pipeline_health,
    )
    return APIResponse[RecruiterOverview](
        success=True,
        message="Recruiter overview fetched successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/generate-questions",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[GenerateQuestionsResponse],
    summary="Generate Tailored Interview Questions",
)
async def generate_interview_questions(
    payload: GenerateQuestionsRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
) -> APIResponse[GenerateQuestionsResponse]:
    """Generate structured interview questions using configured LLM; fails explicitly if LLM is unavailable."""
    _require_tenant_company_id(claims)
    if not (payload.jobTitle or "").strip():
        raise HTTPException(status_code=422, detail="Job title is required to generate interview questions.")

    safe_title = ResponseParser.sanitize_user_input(payload.jobTitle, max_length=200)
    safe_skills = [
        ResponseParser.sanitize_user_input(s, max_length=80)
        for s in (payload.skills or [])
        if str(s).strip()
    ]
    llm = get_llm_client()
    prompt = (
        f"Generate interview questions for role '{safe_title}' (experience level: {payload.experienceLevel}, focus: {payload.category}). "
        f"Relevant skills: {', '.join(safe_skills) if safe_skills else 'as appropriate for the role'}. "
        'Return strictly valid JSON: {"categories": [{"category": "Technical Deep-Dive", "questions": ["..."]}, '
        '{"category": "Behavioral & Leadership", "questions": ["..."]}, '
        '{"category": "Scenario & Problem-Solving", "questions": ["..."]}]}.'
    )
    try:
        raw = await llm.complete(
            prompt=prompt,
            system="You are an expert technical interviewer. Return ONLY valid JSON with realistic interview questions.",
            json_mode=True,
            temperature=0.3,
            num_predict=1500,
        )
    except TimeoutError as exc:
        raise AppException(
            message="AI question generation timed out. Please retry.",
            code="AI_TIMEOUT",
            status_code=504,
        ) from exc
    except Exception as exc:
        raise LLMUnavailableError(f"AI question generation provider unavailable: {exc}") from exc

    parsed = ResponseParser.extract_json_object(raw or "")
    raw_categories = parsed.get("categories") if isinstance(parsed, dict) else None
    if not isinstance(raw_categories, list) or not raw_categories:
        raise AppException(
            message="AI question generation returned an invalid response.",
            code="INVALID_AI_RESPONSE",
            status_code=502,
        )

    categories: list[InterviewQuestionCategory] = []
    for cat in raw_categories:
        if isinstance(cat, dict) and str(cat.get("category") or "").strip():
            qs = [str(q).strip() for q in (cat.get("questions") or []) if str(q).strip()]
            if qs:
                categories.append(InterviewQuestionCategory(category=str(cat["category"]).strip(), questions=qs))

    if not categories:
        raise AppException(
            message="AI question generation produced no valid questions.",
            code="INVALID_AI_RESPONSE",
            status_code=502,
        )

    total_q = sum(len(c.questions) for c in categories)
    data = GenerateQuestionsResponse(
        jobTitle=payload.jobTitle,
        experienceLevel=payload.experienceLevel,
        totalQuestions=total_q,
        questionsByCategory=categories,
    )
    return APIResponse[GenerateQuestionsResponse](
        success=True,
        message=f"Generated {total_q} interview questions for '{payload.jobTitle}'.",
        data=data,
        errors=None,
    )


@router.post(
    "/match-candidates",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[MatchCandidatesResponse],
    summary="Match Candidates Against Job Description",
)
async def match_candidates(
    payload: MatchCandidatesRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[MatchCandidatesResponse]:
    """Score real tenant candidates semantically against a job description using AI matching."""
    company_id = _require_tenant_company_id(claims)
    if not (payload.jobDescription or "").strip() or len(payload.jobDescription.strip()) < 10:
        raise HTTPException(status_code=422, detail="A valid jobDescription is required for candidate matching.")

    if not payload.candidateIds:
        raise HTTPException(status_code=422, detail="At least one tenant candidateId is required for matching.")

    parsed_ids: list[uuid.UUID] = []
    for raw_id in payload.candidateIds:
        try:
            parsed_ids.append(uuid.UUID(str(raw_id)))
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid candidate UUID: {raw_id}") from exc

    cand_rows = (
        await session.execute(
            select(Candidate).where(
                Candidate.company_id == company_id,
                Candidate.id.in_(parsed_ids),
            )
        )
    ).scalars().all()
    if len(cand_rows) != len(parsed_ids):
        raise HTTPException(status_code=404, detail="One or more candidates were not found in your organization.")

    agent = CandidateMatcherAgent(llm_client=get_llm_client())
    matched_items: list[MatchedCandidateItem] = []

    for cand in cand_rows:
        doc = (
            await session.execute(
                select(AIResumeDocument)
                .where(
                    AIResumeDocument.company_id == company_id,
                    AIResumeDocument.candidate_id == cand.id,
                )
                .order_by(desc(AIResumeDocument.created_at))
                .limit(1)
            )
        ).scalar_one_or_none()
        resume_text = (doc.raw_text or "").strip() if doc else ""
        if not resume_text:
            resume_text = (cand.resume_text or cand.cover_letter or "").strip()
        if not resume_text and cand.skills:
            resume_text = f"Candidate skills: {', '.join(str(s) for s in cand.skills)}. Experience: {cand.years_experience or 0} years."
        if not resume_text:
            raise HTTPException(
                status_code=422,
                detail=f"Candidate {cand.id} has no resume text or parsed resume available for matching.",
            )

        res = await agent.match(
            resume_text=resume_text,
            jd_text=payload.jobDescription,
            candidate_metadata={"location": cand.location},
        )
        overall_pct = round(res.overall_match_score * 100.0, 1)
        skills_pct = round(res.skill_match_score * 100.0, 1)
        exp_pct = round(res.experience_match_score * 100.0, 1)
        rec = "STRONG_HIRE" if overall_pct >= 85 else ("HIRE" if overall_pct >= 75 else "REVIEW")
        cand_name = f"{cand.first_name or ''} {cand.last_name or ''}".strip() or cand.email

        matched_items.append(
            MatchedCandidateItem(
                candidateId=str(cand.id),
                candidateName=cand_name,
                matchScore=overall_pct,
                skillsScore=skills_pct,
                experienceScore=exp_pct,
                matchedSkills=res.matching_skills,
                missingSkills=res.missing_skills,
                recommendation=rec,
            )
        )

    matched_items.sort(key=lambda item: item.matchScore, reverse=True)
    data = MatchCandidatesResponse(
        totalMatched=len(matched_items),
        candidates=matched_items,
    )
    return APIResponse[MatchCandidatesResponse](
        success=True,
        message="Candidate matching completed successfully.",
        data=data,
        errors=None,
    )


@router.post(
    "/screen-resumes",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[ScreenResumesResponse],
    summary="Screen Batch Resumes Against Criteria",
)
async def screen_resumes(
    payload: ScreenResumesRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[ScreenResumesResponse]:
    """Perform AI screening on real resumes/job criteria; requires human review rather than autonomous rejection."""
    company_id = _require_tenant_company_id(claims)
    req_skills = [str(s).strip() for s in (payload.criteria.requiredSkills or []) if str(s).strip()]

    jd_parts: list[str] = []
    if payload.jobId:
        try:
            job_uuid = uuid.UUID(str(payload.jobId))
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail="Invalid jobId UUID.") from exc
        job = (
            await session.execute(
                select(Job).where(
                    Job.id == job_uuid,
                    Job.company_id == company_id,
                    Job.is_deleted == False,
                )
            )
        ).scalar_one_or_none()
        if not job:
            raise HTTPException(status_code=404, detail="Job not found in organization.")
        jd_parts.extend([job.title, job.job_description or "", job.requirements or ""])

    if req_skills:
        jd_parts.append(f"Required skills: {', '.join(req_skills)}")
    if payload.criteria.experienceYears is not None:
        jd_parts.append(f"Required experience: {payload.criteria.experienceYears} years")

    jd_text = "\n".join(p for p in jd_parts if p).strip()
    if len(jd_text) < 10:
        raise HTTPException(
            status_code=422,
            detail="Job ID or screening criteria (skills/experience) is required.",
        )

    items_to_screen: list[dict[str, object]] = []
    if payload.resumes:
        for idx, r in enumerate(payload.resumes):
            if not isinstance(r, dict):
                raise HTTPException(status_code=422, detail=f"Invalid resume payload at index {idx}.")
            raw_text = str(r.get("resumeText") or r.get("raw_text") or r.get("text") or "").strip()
            if not raw_text:
                raise HTTPException(status_code=422, detail=f"Resume at index {idx} is missing resumeText.")
            items_to_screen.append({
                "id": str(r.get("id") or f"res_{idx+1}"),
                "name": str(r.get("name") or f"Resume {idx+1}"),
                "text": raw_text,
                "exp": float(r.get("experienceYears") or 0.0),
            })
    elif payload.resumeUrls:
        for raw_ref in payload.resumeUrls:
            try:
                doc_uuid = uuid.UUID(str(raw_ref))
            except (ValueError, TypeError) as exc:
                raise HTTPException(
                    status_code=422,
                    detail="resumeUrls must reference valid tenant AIResumeDocument UUIDs or provide inline resumes payload.",
                ) from exc
            doc = (
                await session.execute(
                    select(AIResumeDocument).where(
                        AIResumeDocument.id == doc_uuid,
                        AIResumeDocument.company_id == company_id,
                    )
                )
            ).scalar_one_or_none()
            if not doc or not (doc.raw_text or "").strip():
                raise HTTPException(status_code=404, detail=f"Parsed resume document {raw_ref} not found.")
            items_to_screen.append({
                "id": str(doc.id),
                "name": doc.candidate_name or doc.file_name,
                "text": doc.raw_text or "",
                "exp": float(doc.years_experience or 0.0),
            })
    else:
        raise HTTPException(status_code=422, detail="At least one resume or resume document ID is required.")

    agent = CandidateMatcherAgent(llm_client=get_llm_client())
    screened: list[ScreenedResumeItem] = []
    shortlisted = 0

    for item in items_to_screen:
        res = await agent.match(
            resume_text=str(item["text"]),
            jd_text=jd_text,
        )
        overall_pct = round(res.overall_match_score * 100.0, 1)
        status_val = "SHORTLISTED" if overall_pct >= 80.0 else "REVIEW"
        if status_val == "SHORTLISTED":
            shortlisted += 1

        screened.append(
            ScreenedResumeItem(
                identifier=str(item["id"]),
                candidateName=str(item["name"]),
                overallScore=overall_pct,
                experienceYears=float(item["exp"]),
                matchedSkills=res.matching_skills,
                missingSkills=res.missing_skills,
                qualificationStatus=status_val,
                summary=res.overall_explanation or res.skill_analysis or "AI evaluation requires human recruiter review.",
            )
        )

    data = ScreenResumesResponse(
        jobId=payload.jobId,
        totalScreened=len(screened),
        shortlistedCount=shortlisted,
        results=screened,
    )
    return APIResponse[ScreenResumesResponse](
        success=True,
        message=f"Screened {len(screened)} resumes; {shortlisted} shortlisted.",
        data=data,
        errors=None,
    )
