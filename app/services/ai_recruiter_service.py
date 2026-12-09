"""Service layer for AI Recruiter module APIs."""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Dict, List, Optional

from fastapi import UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException, NotFoundException
from app.models.ai_recruitment import (
    AIResumeDocument,
    CandidateMatchScore,
    AIScreeningResult,
    AIRecruitmentInterviewSession,
)
from app.repositories.ai_recruiter_repository import AIRecruiterRepository
from app.repositories.ai_recruitment_repository import AIRecruitmentRepository
from app.schemas.ai_recruiter import (
    CandidateRankResponse,
    CandidateScoreResponse,
    FunnelWeekItem,
    GenerateInterviewQuestionsResponse,
    HiringRecommendationResponse,
    JDMatchResponse,
    MatchDistributionResponse,
    RankedCandidateItem,
    RecruiterDashboardResponse,
    RecruitmentAnalyticsResponse,
    ResumeAnalyzeResponse,
)
from app.services.ai_screening_pipeline_service import AIScreeningPipelineService
from app.services.ats_scoring_service import ATSScoringService
from app.services.candidate_ranking_service import CandidateRankingService
from app.services.ollama_client import ollama_client

logger = logging.getLogger(__name__)


class AIRecruiterService:
    """Business logic service for AI Recruiter endpoints."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = AIRecruiterRepository(session)
        self.ai_recruitment_repo = AIRecruitmentRepository(session)
        self.pipeline_service = AIScreeningPipelineService(session, self.ai_recruitment_repo)
        self.ats_scoring_service = ATSScoringService()
        self.ranking_service = CandidateRankingService()

    async def get_dashboard(self, company_id: Optional[uuid.UUID] = None) -> RecruiterDashboardResponse:
        """Fetch dashboard metrics."""
        kpis = await self.repo.get_dashboard_kpis(company_id=company_id)
        return RecruiterDashboardResponse(**kpis)

    async def get_funnel(self, company_id: Optional[uuid.UUID] = None) -> List[FunnelWeekItem]:
        """Fetch funnel week metrics."""
        funnel_data = await self.repo.get_candidate_funnel(company_id=company_id)
        return [FunnelWeekItem(**item) for item in funnel_data]

    async def get_match_distribution(self, company_id: Optional[uuid.UUID] = None) -> MatchDistributionResponse:
        """Fetch JD match score distribution."""
        dist = await self.repo.get_match_distribution(company_id=company_id)
        return MatchDistributionResponse(**dist)

    async def get_analytics(self, company_id: Optional[uuid.UUID] = None) -> RecruitmentAnalyticsResponse:
        """Fetch recruitment analytics metrics."""
        analytics = await self.repo.get_analytics(company_id=company_id)
        return RecruitmentAnalyticsResponse(**analytics)

    async def get_candidate_score(
        self, candidate_id: uuid.UUID, company_id: Optional[uuid.UUID] = None
    ) -> CandidateScoreResponse:
        """Compute multi-dimensional candidate score from database records."""
        candidate = await self.repo.get_candidate_by_id(candidate_id, company_id)
        if not candidate:
            raise NotFoundException(message=f"Candidate with ID '{candidate_id}' not found.")

        match_record = await self.repo.get_latest_candidate_match(candidate_id, company_id=company_id)
        resume_doc = await self.repo.get_latest_resume_document(candidate_id)

        if not match_record and not (candidate.skills or []) and not resume_doc:
            raise AppException(
                message="Candidate has not completed resume parsing or job matching yet.",
                code="MISSING_EVALUATION_DATA",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        name = f"{candidate.first_name} {candidate.last_name}".strip()

        # Skill Score (strictly from match score or real parsed/stored candidate skills)
        if match_record and match_record.skill_match_score is not None:
            skill_score = float(match_record.skill_match_score)
            if 0.0 < skill_score <= 1.0:
                skill_score *= 100.0
        elif candidate.skills:
            skill_score = min(100.0, float(len(candidate.skills)) * 10.0)
        else:
            skill_score = 0.0

        # Experience Score
        exp_years = float(candidate.years_experience or 0.0)
        if resume_doc and resume_doc.years_experience:
            exp_years = max(exp_years, float(resume_doc.years_experience))
        if match_record and match_record.experience_match_score is not None:
            exp_score = float(match_record.experience_match_score)
            if 0.0 < exp_score <= 1.0:
                exp_score *= 100.0
        else:
            exp_score = min(100.0, exp_years * 10.0) if exp_years > 0 else 0.0

        # Overall Score
        if match_record and match_record.overall_match_score is not None:
            overall_score = float(match_record.overall_match_score)
            if 0.0 < overall_score <= 1.0:
                overall_score *= 100.0
        else:
            overall_score = round((skill_score * 0.5) + (exp_score * 0.5), 1)

        domain_score = float(getattr(match_record, "domain_match_score", 0.0) or 0.0)
        if 0.0 < domain_score <= 1.0:
            domain_score *= 100.0
        availability_score = float(getattr(match_record, "availability_score", 0.0) or 0.0)
        if 0.0 < availability_score <= 1.0:
            availability_score *= 100.0
        confidence_score = float(getattr(match_record, "ai_confidence_score", 0.0) or 0.0)
        if 0.0 < confidence_score <= 1.0:
            confidence_score *= 100.0

        return CandidateScoreResponse(
            candidate_id=candidate_id,
            candidate_name=name,
            overall_score=round(overall_score, 1),
            skill_score=round(skill_score, 1),
            experience_score=round(exp_score, 1),
            culture_score=round(domain_score, 1),
            communication_score=round(confidence_score, 1),
            growth_score=round(availability_score, 1),
        )

    async def get_candidate_recommendation(
        self, candidate_id: uuid.UUID, company_id: Optional[uuid.UUID] = None
    ) -> HiringRecommendationResponse:
        """Get advisory AI Hiring recommendation requiring human review."""
        candidate = await self.repo.get_candidate_by_id(candidate_id, company_id)
        if not candidate:
            raise NotFoundException(message=f"Candidate with ID '{candidate_id}' not found.")

        name = f"{candidate.first_name} {candidate.last_name}".strip()
        screening = await self.repo.get_latest_candidate_screening(candidate_id, company_id=company_id)
        match_record = await self.repo.get_latest_candidate_match(candidate_id, company_id=company_id)

        if not screening and not match_record:
            return HiringRecommendationResponse(
                candidate_id=candidate_id,
                candidate_name=name,
                recommendation="REVIEW",
                confidence=0.0,
                reason="No AI screening or job match evaluation recorded yet; human review required.",
                strengths=[],
                weaknesses=[],
                risk_analysis=[],
            )

        rec = "REVIEW"
        confidence = 0.0
        reason = "Requires human reviewer sign-off based on recorded screening evidence."
        strengths: list[str] = []
        weaknesses: list[str] = []
        risk_analysis: list[str] = []

        if screening:
            confidence = float(screening.confidence * 100.0) if screening.confidence <= 1.0 else float(screening.confidence)
            if screening.decision in ["SHORTLIST", "HIRE"]:
                rec = "STRONG_HIRE" if confidence >= 85.0 else "HIRE"
            else:
                rec = "REVIEW"
            reason = screening.hiring_recommendation or reason
            strengths = list(screening.strengths or [])
            weaknesses = list(screening.weaknesses or [])
            risk_analysis = list(screening.risk_analysis or [])
        elif match_record:
            score = float(match_record.overall_match_score or 0.0)
            if 0.0 < score <= 1.0:
                score *= 100.0
            rec = "HIRE" if score >= 75.0 else "REVIEW"
            confidence = round(score, 1)
            strengths = [f"Matched skills: {', '.join(match_record.matching_skills[:5])}"] if match_record.matching_skills else []
            weaknesses = [f"Missing skills: {', '.join(match_record.missing_skills[:5])}"] if match_record.missing_skills else []
            reason = f"Advised based on {confidence}% stored job match score (human review required)."

        return HiringRecommendationResponse(
            candidate_id=candidate_id,
            candidate_name=name,
            recommendation=rec,
            confidence=round(confidence, 1),
            reason=reason,
            strengths=strengths,
            weaknesses=weaknesses,
            risk_analysis=risk_analysis,
        )

    async def analyze_resume(
        self,
        file: Optional[UploadFile] = None,
        resume_id: Optional[uuid.UUID] = None,
        candidate_id: Optional[uuid.UUID] = None,
        company_id: Optional[uuid.UUID] = None,
        uploaded_by: Optional[uuid.UUID] = None,
    ) -> ResumeAnalyzeResponse:
        """Perform automated resume parsing, skill extraction, and keyword matching."""
        if file:
            res = await self.pipeline_service.process_resume_upload(
                file=file, company_id=company_id, uploaded_by=uploaded_by
            )
            parsed = res.parsed_resume
            return ResumeAnalyzeResponse(
                resume_id=res.resume_id,
                candidate_id=res.candidate_id,
                candidate_name=parsed.candidate_name,
                email=parsed.email,
                phone=parsed.phone,
                skills=parsed.skills,
                experience_years=parsed.total_experience_years,
                education=[e.model_dump() for e in parsed.education],
                certifications=parsed.certifications,
                keywords_matched=parsed.technical_skills[:10],
                parsed_data=parsed.model_dump(),
            )

        resume_doc = None
        if resume_id:
            resume_doc = await self.ai_recruitment_repo.get_resume_document_by_id(resume_id)
        elif candidate_id:
            resume_doc = await self.repo.get_latest_resume_document(candidate_id)

        if not resume_doc:
            raise NotFoundException(message="Resume document not found for analysis.")

        data = resume_doc.parsed_data or {}
        raw_skills = data.get("skills", [])
        if isinstance(raw_skills, dict):
            skills = [str(v) for v in raw_skills.values() if isinstance(v, (str, list))]
        elif isinstance(raw_skills, list):
            skills = [str(x) for x in raw_skills]
        else:
            skills = [str(raw_skills)] if raw_skills else []

        raw_edu = data.get("education", [])
        education = raw_edu if isinstance(raw_edu, list) else []

        raw_cert = data.get("certifications", [])
        certifications = raw_cert if isinstance(raw_cert, list) else []

        raw_kw = data.get("technical_skills", [])
        keywords_matched = raw_kw[:10] if isinstance(raw_kw, list) else []

        return ResumeAnalyzeResponse(
            resume_id=resume_doc.id,
            candidate_id=resume_doc.candidate_id,
            candidate_name=resume_doc.candidate_name or data.get("candidate_name", "Candidate"),
            email=resume_doc.candidate_email or data.get("email"),
            phone=data.get("phone"),
            skills=skills,
            experience_years=float(resume_doc.years_experience or data.get("total_experience_years") or 0.0),
            education=education,
            certifications=certifications,
            keywords_matched=keywords_matched,
            parsed_data=data if isinstance(data, dict) else {},
        )

    async def match_jd(
        self, job_id: uuid.UUID, candidate_id: uuid.UUID, company_id: Optional[uuid.UUID] = None
    ) -> JDMatchResponse:
        """Compute semantic match score between candidate and Job Description within caller's tenant."""
        job = await self.ai_recruitment_repo.get_job_by_id(job_id, company_id=company_id)
        if not job:
            raise NotFoundException(message=f"Job position '{job_id}' not found.")

        jd_text = (getattr(job, "job_description", "") or "").strip()
        if not jd_text:
            raise AppException(
                message="Target job does not have a valid job description to match against.",
                code="INVALID_JOB_DESCRIPTION",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        candidate = await self.repo.get_candidate_by_id(candidate_id, company_id)
        if not candidate:
            raise NotFoundException(message=f"Candidate with ID '{candidate_id}' not found.")

        resume_doc = await self.repo.get_latest_resume_document(candidate_id)
        candidate_skills = list(candidate.skills or [])
        resume_text = ""
        education: list[Any] = []

        if resume_doc:
            resume_text = (resume_doc.raw_text or "").strip()
            if resume_doc.parsed_data and isinstance(resume_doc.parsed_data, dict):
                raw_s = resume_doc.parsed_data.get("skills")
                if isinstance(raw_s, dict):
                    for v in raw_s.values():
                        if isinstance(v, list):
                            candidate_skills.extend([str(x) for x in v])
                        elif isinstance(v, str):
                            candidate_skills.append(v)
                elif isinstance(raw_s, list):
                    candidate_skills.extend([str(x) for x in raw_s])
                raw_edu = resume_doc.parsed_data.get("education")
                if isinstance(raw_edu, list):
                    education = raw_edu

        if not resume_text and not candidate_skills:
            raise AppException(
                message="Candidate resume text or parsed profile skills are required for matching.",
                code="MISSING_RESUME",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        job_skills = [getattr(s, "skill_name", str(s)) for s in (getattr(job, "skills", None) or [])]
        candidate_data = {
            "skills": list(dict.fromkeys(s for s in candidate_skills if str(s).strip())),
            "total_experience_years": float(candidate.years_experience or 0.0),
            "education": education,
            "raw_text": resume_text,
        }
        job_data = {
            "title": getattr(job, "title", "Position"),
            "job_description": jd_text,
            "required_skills": job_skills,
            "min_experience": float(getattr(job, "min_experience", 0) or 0.0),
        }

        ats_result = self.ats_scoring_service.calculate_ats_score(
            candidate_data=candidate_data,
            job_data=job_data,
        )
        if "overall_ats_score" not in ats_result:
            raise AppException(
                message="Scoring engine did not produce an overall ATS score.",
                code="SCORING_FAILED",
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        ats_score = max(0.0, min(100.0, float(ats_result["overall_ats_score"])))
        matched_skills = ats_result.get("matched_skills", [])
        missing_skills = ats_result.get("missing_skills", [])

        # Human review required for low/borderline scores — never auto-reject
        recommendation = "SHORTLIST" if ats_score >= 75.0 else "REVIEW"

        if resume_doc:
            match_score_obj = CandidateMatchScore(
                resume_document_id=resume_doc.id,
                job_id=job_id,
                candidate_id=candidate_id,
                overall_match_score=round(ats_score, 1),
                skill_match_score=round(float(ats_result.get("skill_score", 0.0)), 1),
                experience_match_score=round(float(ats_result.get("experience_score", 0.0)), 1),
                education_match_score=round(float(ats_result.get("education_score", 0.0)), 1),
                matching_skills=matched_skills,
                missing_skills=missing_skills,
                recommendation=recommendation,
                model_used="ATSScoringService-v2",
            )
            self.session.add(match_score_obj)
            await self.session.commit()

        return JDMatchResponse(
            job_id=job_id,
            candidate_id=candidate_id,
            match_score=round(ats_score, 1),
            matched_skills=matched_skills,
            missing_skills=missing_skills,
            recommendation=recommendation,
        )

    async def rank_candidates(
        self,
        job_id: uuid.UUID,
        candidate_ids: Optional[List[uuid.UUID]] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> CandidateRankResponse:
        """Rank candidates strictly from persisted match, experience, and interview data within tenant."""
        job = await self.ai_recruitment_repo.get_job_by_id(job_id, company_id=company_id)
        if not job:
            raise NotFoundException(message=f"Job position '{job_id}' not found.")

        if candidate_ids:
            candidates = [
                c for c_id in candidate_ids
                if (c := await self.repo.get_candidate_by_id(c_id, company_id)) is not None
            ]
        else:
            from app.models.recruitment import Candidate
            from sqlalchemy import select
            stmt = select(Candidate)
            if company_id is not None:
                stmt = stmt.where(Candidate.company_id == company_id)
            res = await self.session.execute(stmt)
            candidates = res.scalars().all()

        ranked_items = []
        for c in candidates:
            match_record = await self.repo.get_latest_candidate_match(c.id, company_id=company_id)
            if match_record and match_record.overall_match_score is not None:
                match_score = float(match_record.overall_match_score)
                if 0.0 < match_score <= 1.0:
                    match_score *= 100.0
            else:
                match_score = 0.0

            def _pct(attr: str) -> float:
                val = getattr(match_record, attr, None) if match_record else None
                if val is None:
                    return 0.0
                num = float(val)
                return round(num * 100.0 if 0.0 < num <= 1.0 else num, 1)

            exp_score = _pct("experience_match_score") or (
                min(100.0, float(c.years_experience or 0.0) * 10.0) if c.years_experience else 0.0
            )
            edu_score = _pct("education_match_score")
            loc_score = _pct("location_match_score")
            salary_score = _pct("salary_match_score")
            notice_score = _pct("availability_score")
            interview_score = 0.0

            total_score = round(
                (match_score * 0.45)
                + (exp_score * 0.25)
                + (edu_score * 0.10)
                + (loc_score * 0.10)
                + (salary_score * 0.05)
                + (notice_score * 0.05),
                1,
            )

            name = f"{c.first_name} {c.last_name}".strip()
            ranked_items.append(
                RankedCandidateItem(
                    rank=0,
                    candidate_id=c.id,
                    candidate_name=name,
                    total_score=total_score,
                    skill_score=round(match_score, 1),
                    experience_score=round(exp_score, 1),
                    education_score=round(edu_score, 1),
                    location_score=round(loc_score, 1),
                    salary_score=round(salary_score, 1),
                    notice_period_score=round(notice_score, 1),
                    previous_interview_score=round(interview_score, 1),
                )
            )

        ranked_items.sort(key=lambda x: x.total_score, reverse=True)
        for i, item in enumerate(ranked_items):
            item.rank = i + 1

        return CandidateRankResponse(
            job_id=job_id,
            total_candidates=len(ranked_items),
            ranked_candidates=ranked_items,
        )

    async def generate_interview_questions(
        self, job_id: uuid.UUID, candidate_id: uuid.UUID, company_id: Optional[uuid.UUID] = None
    ) -> GenerateInterviewQuestionsResponse:
        """Generate AI tailored interview questions (fails explicitly when AI provider is unavailable)."""
        job = await self.ai_recruitment_repo.get_job_by_id(job_id, company_id=company_id)
        if not job:
            raise NotFoundException(message=f"Job position '{job_id}' not found.")

        candidate = await self.repo.get_candidate_by_id(candidate_id, company_id)
        if not candidate:
            raise NotFoundException(message=f"Candidate with ID '{candidate_id}' not found.")

        candidate_name = f"{candidate.first_name} {candidate.last_name}".strip()
        job_title = job.title or "Target Position"
        job_skills = ", ".join([getattr(s, "skill_name", str(s)) for s in job.skills]) if hasattr(job, "skills") and job.skills else "Core skills"

        prompt = f"""
You are an expert technical interviewer. Generate tailored interview questions for candidate {candidate_name} applying for position: {job_title}.
Required Job Skills: {job_skills}
Candidate Experience: {candidate.years_experience or 0} years.

Return ONLY a JSON object with this structure:
{{
  "technical": ["q1", "q2"],
  "behavioral": ["q1", "q2"],
  "scenario_based": ["q1", "q2"],
  "managerial": ["q1", "q2"]
}}
"""
        response_text = await ollama_client.generate_completion(
            prompt=prompt,
            system_prompt="You generate structured JSON interview questions.",
            json_format=True,
        )

        tech_q = []
        beh_q = []
        scen_q = []
        man_q = []

        if response_text:
            try:
                parsed_json = json.loads(response_text)
                tech_q = parsed_json.get("technical", [])
                beh_q = parsed_json.get("behavioral", [])
                scen_q = parsed_json.get("scenario_based", [])
                man_q = parsed_json.get("managerial", [])
            except Exception as e:
                logger.warning("Failed to parse Ollama JSON interview questions: %s", e)

        if not tech_q or not beh_q:
            raise AppException(
                message="AI question generation failed or returned incomplete interview questions.",
                code="AI_UNAVAILABLE",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return GenerateInterviewQuestionsResponse(
            job_id=job_id,
            candidate_id=candidate_id,
            technical=tech_q,
            behavioral=beh_q,
            scenario_based=scen_q,
            managerial=man_q,
        )
