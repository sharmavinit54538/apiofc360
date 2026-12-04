"""AI-assisted Recruitment service — delegates structured JD workflows to JDGeneratorService without fake fallbacks."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from app.core.exceptions import AppException
from app.schemas.recruitment import JobDescriptionStructuredRequest
from app.services.jd_generator_service import get_jd_generator_service
from app.services.jd_normalizer import normalize_job_title

logger = logging.getLogger("app.services.recruitment_ai_service")


class RecruitmentAIService:
    """Thin facade delegating JD & autofill AI generation to JDGeneratorService."""

    _instance: Optional[RecruitmentAIService] = None

    @classmethod
    def get_instance(cls) -> RecruitmentAIService:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    async def get_or_generate_autofill(
        self,
        title: str,
        experience: Optional[str] = None,
        salary_min: Optional[float] = None,
        salary_max: Optional[float] = None,
        currency: Optional[str] = "INR",
        department: Optional[str] = None,
        location: Optional[str] = None,
        work_mode: Optional[str] = "On-site",
        employment_type: Optional[str] = "Full-time",
    ) -> Dict[str, Any]:
        norm_title, _, _, _ = normalize_job_title(title or "", department=department or "")
        if not norm_title:
            raise AppException(message="Job title is required for AI auto-fill.", status_code=422)

        req = JobDescriptionStructuredRequest(
            job_title=norm_title,
            department=department or "",
            employment_type=employment_type or "Full-time",
            work_mode=work_mode or "On-site",
            location=location or work_mode or "On-site",
            experience=experience,
            salary_min=salary_min,
            salary_max=salary_max,
            currency=currency or "INR",
        )
        res = await get_jd_generator_service().generate_structured_jd(req)
        return {
            "department": res.department,
            "employment_type": res.employment_type,
            "location": res.location,
            "work_mode": res.work_mode,
            "vacancies": 1,
            "skills": res.recommended_skills or res.required_skills,
            "description": res.job_overview or res.summary,
            "responsibilities": res.key_responsibilities or res.responsibilities,
            "requirements": res.qualifications,
            "benefits": res.benefits,
        }

    async def get_or_generate_description(
        self,
        title: str,
        department: Optional[str] = "",
        employment_type: Optional[str] = "Full-time",
        location: Optional[str] = "On-site",
        skills: Optional[List[str]] = None,
        experience: Optional[str] = None,
        work_mode: Optional[str] = "On-site",
    ) -> str:
        norm_title, _, _, _ = normalize_job_title(title or "", department=department or "")
        if not norm_title:
            raise AppException(message="Job title is required for AI description generation.", status_code=422)

        req = JobDescriptionStructuredRequest(
            job_title=norm_title,
            department=department or "",
            employment_type=employment_type or "Full-time",
            work_mode=work_mode or "On-site",
            location=location or work_mode or "On-site",
            skills=skills or [],
            experience=experience,
        )
        res = await get_jd_generator_service().generate_structured_jd(req)
        return res.formatted_jd

    async def generate_structured_jd(
        self,
        payload: Any,
        company_context: Optional[Dict[str, Any]] = None,
    ) -> Any:
        return await get_jd_generator_service().generate_structured_jd(payload, company_context)

    async def modify_job_description(
        self,
        current_jd: Any,
        action: str,
        custom_instruction: Optional[str] = None,
    ) -> Any:
        return await get_jd_generator_service().modify_job_description(current_jd, action, custom_instruction)
