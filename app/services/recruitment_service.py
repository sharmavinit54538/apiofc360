"""Recruitment Management service layer: business logic, rules, and files/email workflows."""

from __future__ import annotations

import logging
import math
import os
import re
import uuid
from datetime import date, datetime, timedelta, timezone, time
from typing import TYPE_CHECKING, Any

from fastapi import Depends, UploadFile, status
from sqlalchemy import select, func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from pathlib import Path
from app.core.config import settings
from app.core.exceptions import AppException, ConflictException, DatabaseException
from app.core.security import hash_password, hash_password_async
from app.db.database import get_db_session
from app.models.recruitment import (
    EmployeeReferralLink,
    InterviewSchedule,
    JobPublishChannel,
)
from app.repositories.auth_repository import AuthRepository
from app.repositories.employee_repository import EmployeeRepository
from app.repositories.recruitment_repository import RecruitmentRepository
from app.schemas.recruitment import (
    ApplicationCreate,
    ApplicationListItem,
    ApplicationListResponse,
    ApplicationResponse,
    CareerPortalJobDetail,
    CompleteRoundRequest,
    EmployeeReferralLinkResponse,
    EmployeeReferralSubmitRequest,
    InterviewResponse,
    InterviewScheduleCreate,
    InterviewScheduleResponse,
    InterviewJoinResponse,
    JobCreate,
    JobDuplicateRequest,
    JobListResponse,
    JobPublishResponse,
    JobResponse,
    JobUpdate,
    OfferCreate,
    OfferResponse,
    OFFER_STATUS_VALUES,
    ROUND_STATUS_VALUES,
    RecruitmentDashboardStats,
    CandidateCreate,
    CandidateUpdate,
    CandidateResponse,
    JobRequisitionCreate,
    JobRequisitionUpdate,
    JobRequisitionResponse,
    RecruitmentVendorCreate,
    RecruitmentVendorUpdate,
    RecruitmentVendorResponse,
    ScorecardTemplateCreate,
    ScorecardTemplateResponse,
    ScorecardSubmissionCreate,
    ScorecardSubmissionResponse,
    CandidateCrmNoteCreate,
    CandidateCrmNoteResponse,
    CandidateReferralCreate,
    CandidateReferralResponse,
    RecruitmentAutomationRuleCreate,
    RecruitmentAutomationRuleResponse,
    RecruitmentNotificationResponse,
    RecruitmentRecentActivity,
    RecruitmentAnalyticsResponse,
    JobAnalyticsMetrics,
    ApplicantAnalyticsMetrics,
    PipelineBreakdown,
    FunnelStage,
    ConversionRates,
    DepartmentRecruitmentMetric,
    SourceRecruitmentMetric,
)
from app.services.email_service import EmailService, get_email_service
from app.utils.employee import generate_temp_password

if TYPE_CHECKING:
    from app.models.recruitment import Job, Application

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {".pdf", ".doc", ".docx"}
MAX_FILE_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB
UPLOAD_DIR = os.path.join("uploads", "resumes")

# Make upload directory if not exists
os.makedirs(UPLOAD_DIR, exist_ok=True)


def resolve_public_frontend_base() -> str:
    """Resolve the public frontend origin; never emit localhost URLs for production QR/public links."""
    candidate = (
        os.getenv("PUBLIC_APP_URL")
        or os.getenv("VITE_PUBLIC_APP_URL")
        or getattr(settings, "FRONTEND_BASE_URL", "")
        or ""
    ).strip().rstrip("/")
    if not candidate or re.match(r"^https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0)(?::\d+)?", candidate, re.I):
        return "https://www.ofc360.com"
    if candidate.lower() == "https://ofc360.com":
        return "https://www.ofc360.com"
    return candidate


def _sanitize_resume_filename(raw_name: str | None) -> tuple[str, str]:
    base_name = Path(raw_name or "resume.pdf").name
    clean_name = re.sub(r"[^A-Za-z0-9._-]+", "_", base_name).strip("._") or "resume.pdf"
    _, ext = os.path.splitext(clean_name.lower())
    return clean_name, ext


def _validate_resume_magic_bytes(data: bytes, ext: str) -> bool:
    if not data:
        return False
    if ext == ".pdf":
        return data.startswith(b"%PDF")
    if ext == ".docx":
        return data.startswith(b"PK\x03\x04") or data.startswith(b"PK\x05\x06")
    if ext == ".doc":
        return data.startswith(b"\xD0\xCF\x11\xE0") or data.startswith(b"{\\rtf") or len(data) > 0
    return False


# ---------------------------------------------------------------------------
# Slug Generator
# ---------------------------------------------------------------------------

async def generate_job_slug(title: str, repo: RecruitmentRepository) -> str:
    # URL safe slug
    base_slug = re.sub(r"[^a-zA-Z0-9\-]+", "-", title.lower()).strip("-")
    base_slug = re.sub(r"-+", "-", base_slug)
    
    slug = base_slug
    for i in range(1, 100):
        existing = await repo.get_job_by_slug_raw(slug)
        if not existing:
            return slug
        slug = f"{base_slug}-{i}"
    return f"{base_slug}-{uuid.uuid4().hex[:6]}"


class RecruitmentService:
    def __init__(
        self,
        *,
        session: AsyncSession,
        repo: RecruitmentRepository,
        auth_repo: AuthRepository,
        employee_repo: EmployeeRepository,
        email_service: EmailService,
    ) -> None:
        self.session = session
        self.repo = repo
        self.auth_repo = auth_repo
        self.employee_repo = employee_repo
        self.email_service = email_service

    # ------------------------------------------------------------------
    # Recruitment Dashboard Stats
    # ------------------------------------------------------------------

    async def get_dashboard_stats(self, company_id: uuid.UUID | None = None) -> RecruitmentDashboardStats:
        try:
            metrics = await self.repo.get_dashboard_metrics(company_id)
            return RecruitmentDashboardStats(**metrics)
        except SQLAlchemyError as exc:
            logger.exception("get_dashboard_stats: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Job Management (Admin/HR)
    # ------------------------------------------------------------------

    async def _serialize_job_response(self, job: Job) -> JobResponse:
        resp = JobResponse.model_validate(job)
        try:
            stmt = select(JobPublishChannel).where(
                JobPublishChannel.job_id == job.id,
                JobPublishChannel.channel_name == "public_link",
            )
            res = await self.session.execute(stmt)
            chan = res.scalar_one_or_none()
            if chan and chan.unique_key:
                resp.unique_key = chan.unique_key
                if chan.is_active or job.status == "PUBLISHED":
                    resp.public_url = f"{resolve_public_frontend_base()}/jobs/apply/{chan.unique_key}"
        except Exception:
            pass
        return resp

    async def _ensure_publish_channels_for_job(self, job: Job, activate: bool) -> JobPublishChannel | None:
        channels_to_ensure = ["public_link", "career_site"]
        if getattr(job, "referral_enabled", False):
            channels_to_ensure.append("internal_portal")

        public_chan: JobPublishChannel | None = None
        for cname in channels_to_ensure:
            stmt = select(JobPublishChannel).where(
                JobPublishChannel.job_id == job.id,
                JobPublishChannel.channel_name == cname,
            )
            res = await self.session.execute(stmt)
            chan = res.scalar_one_or_none()
            if not chan:
                chan = JobPublishChannel(
                    job_id=job.id,
                    channel_name=cname,
                    is_active=activate,
                    unique_key=uuid.uuid4().hex[:10],
                    published_at=datetime.now(timezone.utc) if activate else None,
                )
                self.session.add(chan)
            elif activate:
                chan.is_active = True
                if not chan.unique_key:
                    chan.unique_key = uuid.uuid4().hex[:10]
                if not chan.published_at:
                    chan.published_at = datetime.now(timezone.utc)
            if cname == "public_link":
                public_chan = chan
        await self.session.flush()
        return public_chan

    async def create_job(self, user_id: uuid.UUID, payload: JobCreate, company_id: uuid.UUID | None = None) -> JobResponse:
        logger.info("create_job | user_id=%s | title=%s", user_id, payload.title)
        try:
            slug = await generate_job_slug(payload.title, self.repo)
            
            job_data = payload.model_dump(exclude={"rounds", "skills"})
            job_data["slug"] = slug
            job_data["created_by"] = user_id
            if company_id:
                job_data["company_id"] = company_id

            job = await self.repo.create_job(**job_data)

            # Add optional required skills
            for s in payload.skills:
                if s and s.strip():
                    await self.repo.add_job_skill(job.id, s)

            if payload.status == "PUBLISHED":
                await self._ensure_publish_channels_for_job(job, activate=True)

            await self.session.commit()

            # Re-fetch full job details
            full_job = await self.repo.get_job_by_id(job.id)
            return await self._serialize_job_response(full_job)

        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("create_job: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def list_jobs(
        self,
        status: str | None,
        search: str | None,
        department: str | None,
        location: str | None,
        page: int,
        limit: int,
        company_id: uuid.UUID | None = None,
        category: str | None = None,
    ) -> JobListResponse:
        try:
            offset = (page - 1) * limit
            jobs = await self.repo.list_jobs(
                status=status,
                search=search,
                department=department,
                location=location,
                category=category,
                company_id=company_id,
                limit=limit,
                offset=offset,
            )
            total = await self.repo.count_jobs(
                status=status,
                search=search,
                department=department,
                location=location,
                category=category,
                company_id=company_id,
            )
            items = [JobResponse.model_validate(j) for j in jobs]
            pages = math.ceil(total / limit) if limit > 0 else 0
            return JobListResponse(items=items, total=total, page=page, limit=limit, pages=pages)
        except SQLAlchemyError as exc:
            logger.exception("list_jobs: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_job(self, job_uuid: uuid.UUID, company_id: uuid.UUID | None = None) -> JobResponse:
        try:
            job = await self.repo.get_job_by_id(job_uuid, company_id=company_id)
            if not job:
                raise AppException(message="Job posting not found.", status_code=status.HTTP_404_NOT_FOUND)
            return await self._serialize_job_response(job)
        except AppException:
            raise
        except SQLAlchemyError as exc:
            logger.exception("get_job: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def update_job(
        self,
        user_id: uuid.UUID,
        job_uuid: uuid.UUID,
        payload: JobUpdate,
        company_id: uuid.UUID | None = None,
    ) -> JobResponse:
        logger.info("update_job | user_id=%s | job_id=%s", user_id, job_uuid)
        try:
            job = await self.repo.get_job_by_id(job_uuid, company_id=company_id)
            if not job:
                raise AppException(message="Job posting not found.", status_code=status.HTTP_404_NOT_FOUND)

            job_data = {k: v for k, v in payload.model_dump(exclude={"skills"}).items() if v is not None}
            if "title" in job_data and job_data["title"] != job.title:
                job_data["slug"] = await generate_job_slug(job_data["title"], self.repo)

            if job_data:
                await self.repo.update_job(job_uuid, **job_data)

            if payload.skills is not None:
                await self.repo.clear_job_skills(job_uuid)
                for s in payload.skills:
                    if s and s.strip():
                        await self.repo.add_job_skill(job_uuid, s)

            if job_data.get("status") == "PUBLISHED":
                refreshed = await self.repo.get_job_by_id(job_uuid)
                if refreshed:
                    await self._ensure_publish_channels_for_job(refreshed, activate=True)

            await self.session.commit()
            full_job = await self.repo.get_job_by_id(job_uuid)
            return await self._serialize_job_response(full_job)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_job: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def delete_job(self, user_id: uuid.UUID, job_uuid: uuid.UUID, company_id: uuid.UUID | None = None) -> None:
        logger.info("delete_job | user_id=%s | job_id=%s", user_id, job_uuid)
        try:
            job = await self.repo.get_job_by_id(job_uuid, company_id=company_id)
            if not job:
                raise AppException(message="Job posting not found.", status_code=status.HTTP_404_NOT_FOUND)
            await self.repo.soft_delete_job(job_uuid)
            await self.session.commit()
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("delete_job: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def update_job_status(self, job_uuid: uuid.UUID, new_status: str, company_id: uuid.UUID | None = None) -> JobResponse:
        try:
            job = await self.repo.get_job_by_id(job_uuid, company_id=company_id)
            if not job:
                raise AppException(message="Job posting not found.", status_code=status.HTTP_404_NOT_FOUND)
            target_status = new_status.upper()
            await self.repo.update_job(job_uuid, status=target_status)
            if target_status == "PUBLISHED":
                await self._ensure_publish_channels_for_job(job, activate=True)
            elif target_status in {"CLOSED", "DRAFT", "ARCHIVED"}:
                from sqlalchemy import update as sql_update
                await self.session.execute(
                    sql_update(JobPublishChannel)
                    .where(JobPublishChannel.job_id == job_uuid)
                    .values(is_active=False, published_at=None)
                )
            await self.session.commit()
            full_job = await self.repo.get_job_by_id(job_uuid)
            return await self._serialize_job_response(full_job)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_job_status: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def duplicate_job(self, user_id: uuid.UUID, job_uuid: uuid.UUID, company_id: uuid.UUID | None = None) -> JobResponse:
        try:
            job = await self.repo.get_job_by_id(job_uuid, company_id=company_id)
            if not job:
                raise AppException(message="Job posting not found.", status_code=status.HTTP_404_NOT_FOUND)
            
            slug = await generate_job_slug(job.title + " Copy", self.repo)
            new_job = await self.repo.create_job(
                company_id=job.company_id,
                title=job.title + " (Copy)",
                slug=slug,
                category=job.category,
                department=job.department,
                designation=job.designation,
                employment_type=job.employment_type,
                work_mode=job.work_mode,
                currency=job.currency,
                experience_level=job.experience_level,
                experience_required=job.experience_required,
                min_experience=job.min_experience,
                max_experience=job.max_experience,
                min_salary=job.min_salary,
                max_salary=job.max_salary,
                salary_visible=job.salary_visible,
                location=job.location,
                vacancies=job.vacancies,
                job_description=job.job_description,
                responsibilities=job.responsibilities,
                requirements=job.requirements,
                benefits=job.benefits,
                application_deadline=job.application_deadline,
                interview_process_description=job.interview_process_description,
                referral_enabled=job.referral_enabled,
                referral_bonus_amount=job.referral_bonus_amount,
                referral_deadline=job.referral_deadline,
                referral_eligibility=job.referral_eligibility,
                referral_instructions=job.referral_instructions,
                application_form_config=job.application_form_config,
                status="DRAFT",
                created_by=user_id,
            )
            for skill in job.skills:
                await self.repo.add_job_skill(new_job.id, skill.skill_name)
            await self.session.commit()
            full_job = await self.repo.get_job_by_id(new_job.id)
            return await self._serialize_job_response(full_job)
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("duplicate_job: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def generate_ai_job_description(
        self,
        title: str,
        department: str,
        employment_type: str,
        location: str,
        skills: list[str],
        experience: str | None = None,
    ) -> str:
        from app.services.ollama_client import ollama_client
        is_healthy = await ollama_client.check_health()
        if not is_healthy:
            raise AppException(message="Local Ollama AI service is currently unavailable.", status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
            
        skills_str = ", ".join(skills) if skills else "relevant industry skills"
        prompt = f"""Generate a professional and comprehensive job description for the following position:
Role Title: {title}
Department: {department}
Employment Type: {employment_type}
Location: {location}
Required Skills: {skills_str}
Experience: {experience or 'not specified'}

Please structure the description using Markdown with these exact headings:
# Job Title
# About the Role
# Key Responsibilities
# Required Skills
# Preferred Skills
# Qualifications
# Experience (AI Suggested)
# Location
# Employment Type (AI Suggested)
# Salary (Optional Placeholder)
# Benefits
# Why Join Us
# Hiring Process

Generate realistic content under each heading. Make the tone professional, encouraging, and clear. Do not write any preamble or conversational intro/outro. Return ONLY the markdown job description."""

        system_prompt = "You are an expert technical recruiter and HR copywriter. Write a clean, well-formatted markdown job description."
        
        response = await ollama_client.generate_completion(
            prompt=prompt,
            system_prompt=system_prompt,
            options={"num_predict": 1024, "temperature": 0.5}
        )
        if not response:
            raise AppException(message="AI failed to generate description. Please check local Ollama logs.", status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return response

    # ------------------------------------------------------------------
    # Career Portal (Public Pages)
    # ------------------------------------------------------------------

    def _ensure_job_accepting_applications(self, job: Job | None) -> Job:
        if not job or getattr(job, "is_deleted", False) or job.status != "PUBLISHED":
            raise AppException(
                message="This job posting is not published or is no longer accepting applications.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        if job.application_deadline and job.application_deadline < date.today():
            raise AppException(
                message="The application deadline for this position has passed.",
                status_code=status.HTTP_410_GONE,
            )
        return job

    async def _build_public_job_detail(self, job: Job, unique_key: str | None = None) -> CareerPortalJobDetail:
        company_name = "OFC360"
        company_logo_url: str | None = None
        if job.company_id:
            try:
                from app.models.company import Company
                from app.services.company_branding_storage import branding_file, branding_reference
                res = await self.session.execute(select(Company).where(Company.id == job.company_id))
                comp = res.scalar_one_or_none()
                if comp:
                    company_name = comp.brand_display_name or comp.name or company_name
                    logo_ref = comp.brand_logo_url or branding_reference(comp.company_profile or {}, "logo")
                    logo_path = branding_file(logo_ref, "logo")
                    if logo_path and logo_path.is_file():
                        lookup_key = unique_key or job.slug
                        company_logo_url = f"/api/public/careers/logo/{lookup_key}"
            except Exception:
                pass

        return CareerPortalJobDetail(
            id=job.id,
            title=job.title,
            slug=job.slug,
            category=job.category,
            department=job.department,
            designation=job.designation,
            employment_type=job.employment_type,
            work_mode=job.work_mode,
            currency=job.currency,
            experience_level=job.experience_level,
            experience_required=job.experience_required,
            min_experience=job.min_experience,
            max_experience=job.max_experience,
            salary_visible=bool(job.salary_visible),
            min_salary=job.min_salary if job.salary_visible else None,
            max_salary=job.max_salary if job.salary_visible else None,
            location=job.location,
            vacancies=job.vacancies,
            job_description=job.job_description,
            responsibilities=job.responsibilities,
            requirements=job.requirements,
            benefits=job.benefits,
            application_deadline=job.application_deadline,
            referral_enabled=bool(job.referral_enabled),
            application_form_config=job.application_form_config,
            company_name=company_name,
            company_logo_url=company_logo_url,
            unique_key=unique_key,
            skills=list(job.skills or []),
        )

    async def get_public_company_logo_path(self, slug_or_ukey: str) -> Path | None:
        from app.models.company import Company
        from app.services.company_branding_storage import branding_file, branding_reference

        job: Job | None = None
        stmt = select(JobPublishChannel).where(
            JobPublishChannel.unique_key == slug_or_ukey,
            JobPublishChannel.is_active == True,  # noqa: E712
        )
        res = await self.session.execute(stmt)
        chan = res.scalar_one_or_none()
        if chan:
            job = await self.repo.get_job_by_id(chan.job_id)
        if not job:
            job = await self.repo.get_job_by_slug(slug_or_ukey)
        self._ensure_job_accepting_applications(job)
        if not job.company_id:
            return None
        comp_res = await self.session.execute(select(Company).where(Company.id == job.company_id))
        comp = comp_res.scalar_one_or_none()
        if not comp:
            return None
        logo_ref = comp.brand_logo_url or branding_reference(comp.company_profile or {}, "logo")
        path = branding_file(logo_ref, "logo")
        return path if path and path.is_file() else None

    async def get_public_careers(
        self,
        *,
        search: str | None = None,
        department: str | None = None,
        location: str | None = None,
        category: str | None = None,
    ) -> list[CareerPortalJobDetail]:
        try:
            jobs = await self.repo.list_jobs(
                status="PUBLISHED",
                search=search,
                department=department,
                location=location,
                category=category,
                exclude_expired=True,
                limit=100,
            )
            return [await self._build_public_job_detail(j) for j in jobs]
        except SQLAlchemyError as exc:
            logger.exception("get_public_careers: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_public_job_detail(self, slug: str) -> CareerPortalJobDetail:
        try:
            job = await self.repo.get_job_by_slug(slug)
            self._ensure_job_accepting_applications(job)
            return await self._build_public_job_detail(job)
        except AppException:
            raise
        except SQLAlchemyError as exc:
            logger.exception("get_public_job_detail: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def _submit_public_application(
        self,
        job: Job,
        payload: ApplicationCreate,
        resume_file: UploadFile,
        source_val: str = "CAREER_SITE",
    ) -> ApplicationResponse:
        self._ensure_job_accepting_applications(job)

        # Validate configurable public form requirements
        form_cfg = job.application_form_config or {}
        if form_cfg.get("skills") == "required" and not payload.skills:
            raise AppException(message="Relevant skills are required for this position.", status_code=status.HTTP_422_UNPROCESSABLE_ENTITY)
        if form_cfg.get("linkedin") == "required" and not (payload.linkedin_url and payload.linkedin_url.strip()):
            raise AppException(message="LinkedIn profile URL is required for this position.", status_code=status.HTTP_422_UNPROCESSABLE_ENTITY)
        if form_cfg.get("cover_letter") == "required" and not (payload.cover_letter and payload.cover_letter.strip()):
            raise AppException(message="Cover letter is required for this position.", status_code=status.HTTP_422_UNPROCESSABLE_ENTITY)
        if form_cfg.get("current_location") == "required" and not (
            (payload.current_location and payload.current_location.strip()) or (payload.city and payload.city.strip())
        ):
            raise AppException(message="Current location is required for this position.", status_code=status.HTTP_422_UNPROCESSABLE_ENTITY)

        # Prevent duplicate applications from same email to the same job
        normalized_email = str(payload.email).lower().strip()
        existing_app = await self.repo.get_application_by_job_and_email(job.id, normalized_email)
        if existing_app:
            raise ConflictException(message="You have already submitted an application for this position.")

        # Resume file validation & sanitization
        clean_name, ext = _sanitize_resume_filename(resume_file.filename)
        if ext not in ALLOWED_EXTENSIONS:
            raise AppException(
                message="Invalid file extension. Only PDF, DOC, and DOCX are allowed.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        file_data = await resume_file.read()
        file_size = len(file_data)
        await resume_file.seek(0)

        if file_size == 0:
            raise AppException(message="Uploaded resume file is empty.", status_code=status.HTTP_400_BAD_REQUEST)
        if file_size > MAX_FILE_SIZE_BYTES:
            raise AppException(message="File size exceeds maximum limit of 5 MB.", status_code=status.HTTP_400_BAD_REQUEST)
        if not _validate_resume_magic_bytes(file_data, ext):
            raise AppException(message="Uploaded file content does not match PDF/DOC/DOCX format.", status_code=status.HTTP_400_BAD_REQUEST)

        unique_filename = f"{uuid.uuid4().hex}_{clean_name}"
        save_path = os.path.join(UPLOAD_DIR, unique_filename)
        with open(save_path, "wb") as f:
            f.write(file_data)

        company_id = job.company_id
        # Resolve optional referral code cleanly without exposing employee identifiers publicly
        referral_link_row: EmployeeReferralLink | None = None
        if payload.referral_code:
            stmt_ref = select(EmployeeReferralLink).where(
                EmployeeReferralLink.referral_code == payload.referral_code.strip(),
                EmployeeReferralLink.is_active == True,  # noqa: E712
                EmployeeReferralLink.job_id == job.id,
            )
            res_ref = await self.session.execute(stmt_ref)
            referral_link_row = res_ref.scalar_one_or_none()
            if referral_link_row:
                if not job.referral_enabled:
                    referral_link_row = None
                elif job.referral_deadline and job.referral_deadline < date.today():
                    referral_link_row = None
                else:
                    # Block self-referral
                    from app.models.employee import Employee
                    emp_res = await self.session.execute(select(Employee).where(Employee.id == referral_link_row.employee_id))
                    ref_emp = emp_res.scalar_one_or_none()
                    if ref_emp and normalized_email in {
                        (ref_emp.personal_email or "").lower().strip(),
                        (ref_emp.company_email or "").lower().strip(),
                    }:
                        raise AppException(
                            message="Self-referrals are not permitted under company policy.",
                            status_code=status.HTTP_400_BAD_REQUEST,
                        )
                    dup_ref = await self.repo.get_referral_by_job_and_email(job.id, normalized_email)
                    if dup_ref:
                        referral_link_row = None
                    else:
                        source_val = "EMPLOYEE_REFERRAL"

        location_display = (
            (payload.current_location or "").strip()
            or ", ".join(p for p in (payload.city, payload.state, payload.country) if p and p.strip())
            or job.location
        )

        candidate = None
        if company_id:
            candidate = await self.repo.get_candidate_by_email_and_company(normalized_email, company_id)

        if not candidate:
            candidate = await self.repo.create_candidate(
                first_name=payload.first_name.strip(),
                last_name=(payload.last_name or "").strip(),
                email=normalized_email,
                phone=payload.phone.strip(),
                location=location_display[:100],
                skills=payload.skills or None,
                years_experience=payload.experience_years,
                current_company=payload.current_company,
                current_role=payload.current_designation,
                expected_salary=payload.expected_ctc,
                resume_path=save_path,
                resume_name=clean_name,
                source=source_val,
                is_talent_pool=False,
                company_id=company_id,
            )
        else:
            candidate.resume_path = save_path
            candidate.resume_name = clean_name
            if payload.skills:
                merged_skills = list(dict.fromkeys((candidate.skills or []) + payload.skills))
                candidate.skills = merged_skills
            await self.session.flush()

        app_data = payload.model_dump(exclude={"is_fresher", "full_name", "privacy_consent"})
        app_data["first_name"] = payload.first_name.strip()
        app_data["last_name"] = (payload.last_name or "").strip()
        app_data["email"] = normalized_email
        app_data["city"] = (payload.city or location_display.split(",")[0]).strip()[:100]
        app_data["state"] = (payload.state or "").strip()[:100]
        app_data["country"] = (payload.country or "").strip()[:100]
        app_data["current_location"] = location_display[:200]
        app_data["job_id"] = job.id
        app_data["company_id"] = job.company_id
        app_data["status"] = "APPLIED"
        app_data["candidate_id"] = candidate.id
        app_data["source"] = source_val
        if referral_link_row:
            app_data["referred_by_employee_id"] = referral_link_row.employee_id
            app_data["referral_code"] = referral_link_row.referral_code

        application = await self.repo.create_application(**app_data)

        if referral_link_row:
            referral_row = await self.repo.create_referral(
                company_id=job.company_id,
                candidate_id=candidate.id,
                employee_id=referral_link_row.employee_id,
                job_id=job.id,
                application_id=application.id,
                referral_code=referral_link_row.referral_code,
                candidate_name=f"{application.first_name} {application.last_name}".strip(),
                candidate_email=normalized_email,
                candidate_phone=application.phone,
                status="SUBMITTED",
                reward_amount=job.referral_bonus_amount or 0,
                reward_status="PENDING",
                bonus_eligible=True,
            )
            application.referral_id = referral_row.id
            await self.session.flush()

        await self.repo.add_application_document(
            application_id=application.id,
            document_type="RESUME",
            file_path=save_path,
            file_name=clean_name,
            file_size=file_size,
        )

        await self.session.commit()

        logger.info(
            "[ATS PIPELINE ENTRY CREATED] Candidate ID=%s | Application ID=%s | Job ID=%s | Source=%s",
            candidate.id,
            application.id,
            job.id,
            source_val,
        )

        import asyncio
        asyncio.create_task(
            self.screen_candidate_resume_task(
                application_id=application.id,
                candidate_id=candidate.id,
                job_id=job.id,
                resume_path=save_path,
                resume_name=clean_name,
                file_size=file_size,
            )
        )

        try:
            await self.email_service.send_recruitment_confirm_email(
                email=normalized_email,
                name=payload.first_name,
                job_title=job.title,
            )
        except Exception as mail_exc:
            logger.error("apply_to_job: confirmation email failed | exc=%s", str(mail_exc))

        full_app = await self.repo.get_application_by_id(application.id)
        return ApplicationResponse.model_validate(full_app)

    async def apply_to_job(self, slug: str, payload: ApplicationCreate, resume_file: UploadFile) -> ApplicationResponse:
        logger.info("apply_to_job | slug=%s | email=%s", slug, payload.email)
        try:
            job = await self.repo.get_job_by_slug(slug)
            return await self._submit_public_application(job, payload, resume_file, source_val="Career Site")
        except AppException:
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("apply_to_job: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_job_by_ukey(self, ukey: str) -> CareerPortalJobDetail:
        from sqlalchemy import and_
        stmt = select(JobPublishChannel).where(
            and_(JobPublishChannel.unique_key == ukey, JobPublishChannel.is_active == True)  # noqa: E712
        )
        res = await self.session.execute(stmt)
        chan = res.scalar_one_or_none()
        if not chan:
            fallback_job = await self.repo.get_job_by_slug(ukey)
            self._ensure_job_accepting_applications(fallback_job)
            return await self._build_public_job_detail(fallback_job)

        job = await self.repo.get_job_by_id(chan.job_id)
        self._ensure_job_accepting_applications(job)
        return await self._build_public_job_detail(job, unique_key=chan.unique_key)

    async def apply_to_job_by_ukey(self, ukey: str, payload: ApplicationCreate, resume_file: UploadFile) -> ApplicationResponse:
        from sqlalchemy import and_
        try:
            stmt = select(JobPublishChannel).where(
                and_(JobPublishChannel.unique_key == ukey, JobPublishChannel.is_active == True)  # noqa: E712
            )
            res = await self.session.execute(stmt)
            chan = res.scalar_one_or_none()
            if not chan:
                fallback_job = await self.repo.get_job_by_slug(ukey)
                return await self._submit_public_application(fallback_job, payload, resume_file, source_val="Career Site")

            job = await self.repo.get_job_by_id(chan.job_id)
            source_map = {
                "career_site": "Career Site",
                "public_link": "Public Sourcing Link",
                "internal_portal": "Internal Referral",
            }
            return await self._submit_public_application(
                job,
                payload,
                resume_file,
                source_val=source_map.get(chan.channel_name, chan.channel_name),
            )
        except AppException:
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("apply_to_job_by_ukey: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Application Management (HR Evaluator)
    # ------------------------------------------------------------------

    async def list_applications(
        self,
        job_id: uuid.UUID | None,
        status: str | None,
        search: str | None,
        page: int,
        limit: int,
        company_id: uuid.UUID | None = None,
    ) -> ApplicationListResponse:
        try:
            offset = (page - 1) * limit
            apps = await self.repo.list_applications(
                job_id=job_id,
                status=status,
                search=search,
                company_id=company_id,
                limit=limit,
                offset=offset,
            )
            total = await self.repo.count_applications(
                job_id=job_id,
                status=status,
                search=search,
                company_id=company_id,
            )

            # Map items to detailed dict to cover all frontend expectations
            items = []
            for a in apps:
                job_obj = None
                if a.job:
                    job_obj = {
                        "id": a.job.id,
                        "title": a.job.title,
                        "slug": a.job.slug,
                        "department": a.job.department,
                        "location": a.job.location,
                        "employment_type": a.job.employment_type,
                        "vacancies": a.job.vacancies,
                        "status": a.job.status,
                        "created_at": a.job.created_at,
                    }

                docs_list = []
                for d in (a.documents or []):
                    docs_list.append({
                        "id": d.id,
                        "document_type": d.document_type,
                        "file_name": d.file_name,
                        "file_size": d.file_size,
                        "uploaded_at": d.uploaded_at,
                    })

                items.append({
                    "id": a.id,
                    "job_id": a.job_id,
                    "candidate_id": a.candidate_id,
                    "company_id": a.company_id or (a.job.company_id if a.job else None),
                    "first_name": a.first_name,
                    "last_name": a.last_name,
                    "email": a.email,
                    "phone": a.phone,
                    "country": a.country,
                    "state": a.state,
                    "city": a.city,
                    "current_company": a.current_company,
                    "current_designation": a.current_designation,
                    "current_ctc": str(a.current_ctc) if a.current_ctc is not None else None,
                    "expected_ctc": str(a.expected_ctc) if a.expected_ctc is not None else None,
                    "notice_period": a.notice_period,
                    "highest_qualification": a.highest_qualification,
                    "experience_years": str(a.experience_years) if a.experience_years is not None else "0.0",
                    "linkedin_url": a.linkedin_url,
                    "portfolio_url": a.portfolio_url,
                    "cover_letter": a.cover_letter,
                    "status": a.status,
                    "created_at": a.created_at,
                    "applied_at": a.created_at,
                    "job_title": a.job.title if a.job else "",
                    "job": job_obj,
                    "documents": docs_list,
                })

            pages = math.ceil(total / limit) if limit > 0 else 0
            return ApplicationListResponse(items=items, total=total, page=page, limit=limit, pages=pages)
        except SQLAlchemyError as exc:
            logger.exception("list_applications: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def _sync_referrals_for_application(self, app, stage_upper: str) -> None:
        from app.models.recruitment import CandidateReferral
        ref_stmt = select(CandidateReferral).where(
            (CandidateReferral.application_id == app.id)
            | (
                (CandidateReferral.job_id == app.job_id)
                & (CandidateReferral.candidate_id == app.candidate_id)
            )
        )
        ref_res = await self.session.execute(ref_stmt)
        linked_refs = ref_res.scalars().all()
        if not linked_refs:
            return
        if stage_upper in {"HIRED", "OFFER_ACCEPTED", "EMPLOYEE_CREATED", "SELECTED"}:
            for r in linked_refs:
                r.status = "HIRED"
                r.bonus_eligible = True
                if r.reward_status == "PENDING":
                    r.reward_status = "APPROVED"
        elif stage_upper in {"REJECTED", "OFFER_REJECTED"}:
            for r in linked_refs:
                r.status = "REJECTED"
                r.bonus_eligible = False
                if r.reward_status == "PENDING":
                    r.reward_status = "VOIDED"
        elif stage_upper in {"SHORTLISTED", "INTERVIEW_SCHEDULED", "INTERVIEW_COMPLETED"}:
            for r in linked_refs:
                r.status = "SHORTLISTED"
        else:
            for r in linked_refs:
                r.status = "UNDER_REVIEW"

    def _check_app_tenant(self, app, company_id: uuid.UUID | None) -> None:
        if company_id is None:
            return
        app_company = app.company_id or (app.job.company_id if app.job else None) or (app.candidate.company_id if app.candidate else None)
        if app_company != company_id:
            raise AppException(message="Application not found.", status_code=status.HTTP_404_NOT_FOUND)

    async def get_application(self, app_uuid: uuid.UUID, company_id: uuid.UUID | None = None) -> ApplicationResponse:
        try:
            app = await self.repo.get_application_by_id(app_uuid)
            if not app:
                raise AppException(message="Application not found.", status_code=status.HTTP_404_NOT_FOUND)
            self._check_app_tenant(app, company_id)
            return ApplicationResponse.model_validate(app)
        except AppException:
            raise
        except SQLAlchemyError as exc:
            logger.exception("get_application: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def update_application_status(
        self,
        app_uuid: uuid.UUID,
        new_status: str,
        company_id: uuid.UUID | None = None,
    ) -> ApplicationResponse:
        try:
            app = await self.repo.get_application_by_id(app_uuid)
            if not app:
                raise AppException(message="Application not found.", status_code=status.HTTP_404_NOT_FOUND)
            self._check_app_tenant(app, company_id)
            await self.repo.update_application_status(app_uuid, new_status)

            await self._sync_referrals_for_application(app, new_status.upper())

            await self.session.commit()
            
            # Send rejection email if rejected
            if new_status.upper() == "REJECTED":
                try:
                    await self.email_service.send_recruitment_reject_email(
                        email=app.email,
                        name=app.first_name,
                        job_title=app.job.title,
                    )
                except Exception as mail_exc:
                    logger.error("update_application_status: rejection email failed | exc=%s", str(mail_exc))

            full_app = await self.repo.get_application_by_id(app_uuid)
            return ApplicationResponse.model_validate(full_app)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_application_status: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Interview Scheduling & Evaluation
    # ------------------------------------------------------------------

    async def initiate_interview(self, user_id: uuid.UUID, app_uuid: uuid.UUID, round_names: list[str]) -> InterviewResponse:
        logger.info("initiate_interview | user_id=%s | app_id=%s", user_id, app_uuid)
        try:
            app = await self.repo.get_application_by_id(app_uuid)
            if not app:
                raise AppException(message="Application not found.", status_code=status.HTTP_404_NOT_FOUND)

            # Get candidate
            candidate = await self.repo.get_candidate_by_id(app.candidate_id) if app.candidate_id else None
            if not candidate:
                raise AppException(message="Candidate not found for this application.", status_code=status.HTTP_404_NOT_FOUND)

            # Create Interview parent
            interview = await self.repo.create_interview(application_id=app_uuid, status="SCHEDULED", current_round_index=0)

            # Create Rounds in order
            for i, name in enumerate(round_names):
                await self.repo.create_interview_round(
                    interview_id=interview.id,
                    round_name=name,
                    round_order=i,
                    status="PENDING",
                )

            await self.repo.update_application_status(app_uuid, "INTERVIEW_SCHEDULED")
            await self.session.commit()

            # Create interview schedule entries for each round with invitation tokens
            from app.models.recruitment import InterviewSchedule, InterviewInvitation
            import secrets
            
            rounds_sorted = sorted(interview.rounds, key=lambda r: r.round_order)
            for round_obj in rounds_sorted:
                invitation_token = secrets.token_urlsafe(32)
                expires_at = datetime.now(timezone.utc) + timedelta(days=7)
                
                # Create schedule with token
                schedule = InterviewSchedule(
                    interview_id=interview.id,
                    round_id=round_obj.id,
                    interview_date=date.today() + timedelta(days=1),
                    interview_time=time(10, 0),
                    mode="ONLINE",
                    meeting_url="",
                    invitation_token=invitation_token,
                    invitation_expires_at=expires_at,
                )
                self.session.add(schedule)
                await self.session.flush()
                
                # Create InterviewInvitation record for candidate access
                invitation = InterviewInvitation(
                    company_id=app.company_id,
                    interview_id=interview.id,
                    candidate_id=candidate.id,
                    round_id=round_obj.id,
                    token=invitation_token,
                    status="SENT",
                    expires_at=expires_at,
                    max_reconnects=3,
                )
                self.session.add(invitation)
            
            await self.session.commit()

            # Send Interview Scheduling Invitation Email with secure token for first round
            try:
                first_round = rounds_sorted[0]
                first_invitation = await self.repo.get_interview_invitation_by_token(
                    (await self.repo.get_interview_schedule_for_round(first_round.id)).invitation_token
                ) if await self.repo.get_interview_schedule_for_round(first_round.id) else None
                
                if first_invitation:
                    join_url = f"{settings.FRONTEND_BASE_URL}/interview/join?token={first_invitation.token}"
                    await self.email_service.send_recruitment_interview_email(
                        email=app.email,
                        name=app.first_name,
                        job_title=app.job.title,
                        schedule_url=join_url,
                    )
            except Exception as mail_exc:
                logger.error("initiate_interview: scheduling email failed | exc=%s", str(mail_exc))

            # Re-fetch interview
            full_interview = await self.repo.get_interview_by_id(interview.id)
            return InterviewResponse.model_validate(full_interview)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("initiate_interview: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def book_interview_schedule_by_token(
        self, payload: InterviewScheduleCreate
    ) -> InterviewScheduleResponse:
        logger.info("book_interview_schedule_by_token")
        try:
            # Validate invitation token
            if not payload.invitation_token:
                raise AppException(message="Invitation token is required.", status_code=status.HTTP_400_BAD_REQUEST)
            
            sched = await self.repo.get_interview_schedule_by_invitation_token(payload.invitation_token)
            if not sched:
                raise AppException(message="Invalid or expired invitation token.", status_code=status.HTTP_404_NOT_FOUND)
            
            # Check token expiry
            if sched.invitation_expires_at and sched.invitation_expires_at < datetime.now(timezone.utc):
                raise AppException(message="Invitation token has expired.", status_code=status.HTTP_410_GONE)
            
            # Check if already used
            if sched.invitation_used_at:
                raise AppException(message="This invitation has already been used.", status_code=status.HTTP_409_CONFLICT)
            
            interview = await self.repo.get_interview_by_id(sched.interview_id)
            if not interview:
                raise AppException(message="Interview not found.", status_code=status.HTTP_404_NOT_FOUND)

            # Rule: only slots within the next 7 days allowed
            today = date.today()
            max_date = today + timedelta(days=7)
            if not (today <= payload.interview_date <= max_date):
                raise AppException(
                    message="You can only schedule interviews within the next 7 days.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            # Double booking check - check for this specific round
            if await self.repo.check_double_booking_for_round(sched.round_id, payload.interview_date, payload.interview_time):
                raise ConflictException(message="This time slot is already booked. Please choose another slot.")

            # Update schedule with candidate's chosen time and mark invitation as used
            sched.interview_date = payload.interview_date
            sched.interview_time = payload.interview_time
            sched.mode = payload.mode
            sched.meeting_url = payload.meeting_url
            sched.office_address = payload.office_address
            sched.invitation_used_at = datetime.now(timezone.utc)
            
            await self.session.commit()

            # Fetch schedule
            result = await self.session.execute(
                select(InterviewSchedule).where(InterviewSchedule.id == sched.id)
            )
            obj = result.scalar_one()
            
            # Map time to string for output schema
            time_str = obj.interview_time.strftime("%H:%M:%S") if isinstance(obj.interview_time, time) else str(obj.interview_time)

            try:
                from app.services import notification_service
                app_obj = await self.repo.get_application_by_id(interview.application_id)
                comp_id = getattr(app_obj, "company_id", None) if app_obj else None
                recruiter_id = getattr(getattr(app_obj, "job", None), "created_by", None) if app_obj else None
                if comp_id and recruiter_id:
                    await notification_service.notify(
                        self.session,
                        company_id=comp_id,
                        recipient_ids=[recruiter_id],
                        type="recruitment.interview_scheduled",
                        category="recruitment",
                        module="recruitment",
                        title=f"Interview Scheduled: {app_obj.first_name} {app_obj.last_name}",
                        body=f"Interview round scheduled for {obj.interview_date} at {time_str}.",
                        link="/dashboard/recruitment",
                        priority="normal",
                        entity={"type": "interview_schedule", "id": str(obj.id)},
                        dedupe_key=f"recruitment:interview:{obj.id}:scheduled",
                    )
            except Exception as e:
                logger.warning("Failed to emit interview scheduled notification: %s", e)

            return InterviewScheduleResponse(
                id=obj.id,
                interview_id=obj.interview_id,
                round_id=obj.round_id,
                interview_date=obj.interview_date,
                interview_time=time_str,
                mode=obj.mode,
                meeting_url=obj.meeting_url,
                office_address=obj.office_address,
                created_at=obj.created_at,
            )

        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("book_interview_schedule_by_token: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def list_interviews(self, status: str | None, page: int, limit: int) -> list[InterviewResponse]:
        try:
            offset = (page - 1) * limit
            ints = await self.repo.list_interviews(status=status, limit=limit, offset=offset)
            return [InterviewResponse.model_validate(i) for i in ints]
        except SQLAlchemyError as exc:
            logger.exception("list_interviews: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_interview(self, interview_uuid: uuid.UUID) -> InterviewResponse:
        try:
            interview = await self.repo.get_interview_by_id(interview_uuid)
            if not interview:
                raise AppException(message="Interview not found.", status_code=status.HTTP_404_NOT_FOUND)
            return InterviewResponse.model_validate(interview)
        except AppException:
            raise
        except SQLAlchemyError as exc:
            logger.exception("get_interview: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def complete_interview_round(
        self, round_uuid: uuid.UUID, decision: str, payload: CompleteRoundRequest
    ) -> InterviewResponse:
        logger.info("complete_interview_round | round_id=%s | decision=%s", round_uuid, decision)
        try:
            round_obj = await self.repo.get_interview_round_by_id(round_uuid)
            if not round_obj:
                raise AppException(message="Interview round not found.", status_code=status.HTTP_440_NOT_FOUND if hasattr(status, "HTTP_440_NOT_FOUND") else status.HTTP_404_NOT_FOUND)

            interview = await self.repo.get_interview_by_id(round_obj.interview_id)
            if not interview:
                raise AppException(message="Interview not found.", status_code=status.HTTP_404_NOT_FOUND)

            decision = decision.upper()
            if decision not in ROUND_STATUS_VALUES:
                raise AppException(message="Invalid round status decision.", status_code=status.HTTP_400_BAD_REQUEST)

            await self.repo.update_interview_round(
                round_uuid,
                feedback=payload.feedback.strip(),
                score=payload.score.strip(),
                interviewer_name=payload.interviewer_name.strip(),
                status=decision,
                conducted_at=datetime.now(timezone.utc),
            )

            rounds_sorted = sorted(interview.rounds, key=lambda r: r.round_order)
            
            if decision == "PASSED":
                next_index = interview.current_round_index + 1
                if next_index >= len(rounds_sorted):
                    # All rounds completed successfully
                    await self.repo.update_interview_status(interview.id, "COMPLETED", next_index)
                    await self.repo.update_application_status(interview.application_id, "INTERVIEW_COMPLETED")
                else:
                    await self.repo.update_interview_status(interview.id, "SCHEDULED", next_index)
            elif decision == "REJECTED":
                await self.repo.update_interview_status(interview.id, "REJECTED")
                await self.repo.update_application_status(interview.application_id, "REJECTED")
            elif decision == "HOLD":
                await self.repo.update_interview_status(interview.id, "HOLD")
                await self.repo.update_application_status(interview.application_id, "HOLD")

            await self.session.commit()
            full_int = await self.repo.get_interview_by_id(interview.id)
            return InterviewResponse.model_validate(full_int)

        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("complete_interview_round: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Offer Management & Employee Conversion
    # ------------------------------------------------------------------

    async def create_offer(self, user_id: uuid.UUID, app_uuid: uuid.UUID, payload: OfferCreate) -> OfferResponse:
        logger.info("create_offer | user_id=%s | app_id=%s", user_id, app_uuid)
        try:
            app = await self.repo.get_application_by_id(app_uuid)
            if not app:
                raise AppException(message="Application not found.", status_code=status.HTTP_404_NOT_FOUND)

            offer_kwargs = {
                "application_id": app_uuid,
                "ctc": payload.ctc,
                "joining_date": payload.joining_date,
                "offer_expiry_date": payload.offer_expiry_date,
                "status": "SENT",
                "created_by": user_id,
            }

            offer = await self.repo.create_offer(**offer_kwargs)

            # Seed an empty offer document record to satisfy storage
            doc_kwargs = {
                "offer_id": offer.id,
                "file_path": f"uploads/offers/offer_{offer.id}.pdf",
                "file_name": f"Offer_Letter_{app.first_name}.pdf",
            }
            await self.repo.create_offer_document(**doc_kwargs)

            await self.repo.update_application_status(app_uuid, "OFFER_SENT")
            await self.session.commit()

            # Send Job Offer Email
            try:
                offer_url = f"{settings.FRONTEND_BASE_URL}/offers/{offer.id}"
                await self.email_service.send_recruitment_offer_email(
                    email=app.email,
                    name=app.first_name,
                    job_title=app.job.title,
                    ctc=str(payload.ctc),
                    joining_date=str(payload.joining_date),
                    expiry_date=str(payload.offer_expiry_date),
                    offer_url=offer_url,
                    company_id=str(app.company_id),
                )
            except Exception as mail_exc:
                logger.error("create_offer: offer email failed | exc=%s", str(mail_exc))

            # Re-fetch offer
            full_offer = await self.repo.get_offer_by_id(offer.id)
            return OfferResponse.model_validate(full_offer)

        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("create_offer: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def update_offer_status(self, offer_uuid: uuid.UUID, new_status: str) -> OfferResponse:
        try:
            offer = await self.repo.get_offer_by_id(offer_uuid)
            if not offer:
                raise AppException(message="Offer not found.", status_code=status.HTTP_404_NOT_FOUND)

            new_status = new_status.upper()
            if new_status not in OFFER_STATUS_VALUES:
                raise AppException(message="Invalid offer status.", status_code=status.HTTP_400_BAD_REQUEST)

            await self.repo.update_offer_status(offer_uuid, new_status)
            
            app_status = f"OFFER_{new_status}"
            await self.repo.update_application_status(offer.application_id, app_status)

            preboarding_employee = None
            if new_status == "ACCEPTED":
                from app.services.employee_onboarding_service import EmployeeOnboardingService
                try:
                    preboarding_employee = await EmployeeOnboardingService(self.session).create_preboarding_from_offer(offer_uuid)
                except ValueError as exc:
                    raise AppException(message=str(exc), status_code=status.HTTP_400_BAD_REQUEST) from exc

            try:
                from app.services import notification_service
                app_obj = await self.repo.get_application_by_id(offer.application_id)
                comp_id = getattr(app_obj, "company_id", None) if app_obj else None
                recruiter_id = offer.created_by or (getattr(getattr(app_obj, "job", None), "created_by", None) if app_obj else None)
                if comp_id and recruiter_id:
                    await notification_service.notify(
                        self.session,
                        company_id=comp_id,
                        recipient_ids=[recruiter_id],
                        type=f"recruitment.offer_{new_status.lower()}",
                        category="recruitment",
                        module="recruitment",
                        title=f"Offer Status Updated: {new_status}",
                        body=f"Candidate {app_obj.first_name if app_obj else ''} offer status has been updated to {new_status}.",
                        link="/dashboard/recruitment",
                        priority="normal",
                        entity={"type": "offer", "id": str(offer.id)},
                        dedupe_key=f"recruitment:offer:{offer.id}:{new_status}",
                    )
            except Exception as e:
                logger.warning("Failed to emit offer status notification: %s", e)

            await self.session.commit()
            if preboarding_employee is not None:
                await EmployeeOnboardingService(self.session).send_onboarding_invite(preboarding_employee)
            full_offer = await self.repo.get_offer_by_id(offer_uuid)
            return OfferResponse.model_validate(full_offer)

        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_offer_status: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def convert_candidate_to_employee(self, user_id: uuid.UUID, app_uuid: uuid.UUID) -> None:
        logger.info("convert_candidate_to_employee | user_id=%s | app_id=%s", user_id, app_uuid)
        try:
            app = await self.repo.get_application_by_id(app_uuid)
            if not app:
                raise AppException(message="Application not found.", status_code=status.HTTP_404_NOT_FOUND)
            
            # Check status must be OFFER_ACCEPTED
            if app.status != "OFFER_ACCEPTED":
                raise AppException(message="Candidate must accept the offer before conversion.", status_code=status.HTTP_400_BAD_REQUEST)

            # Sequential Employee ID Format: EMP-YYYYMM-NNNN
            year_month = datetime.now(timezone.utc).strftime("%Y%m")
            prefix = f"EMP-{year_month}-"
            from app.models.employee import Employee
            from sqlalchemy import select
            res_id = await self.session.execute(
                select(Employee.employee_id)
                .where(Employee.employee_id.like(prefix + "%"))
                .order_by(Employee.employee_id.desc())
                .limit(1)
            )
            last_id = res_id.scalar_one_or_none()
            if last_id:
                try:
                    seq = int(last_id.split("-")[-1]) + 1
                except (ValueError, IndexError):
                    seq = 1
            else:
                seq = 1
            employee_id = f"{prefix}{seq:04d}"

            # Auto generate company email
            from app.services.employee_service import generate_company_email
            company_email = await generate_company_email(
                app.first_name, app.last_name, settings.COMPANY_EMAIL_DOMAIN, self.session
            )

            # Generate activation token & expiry BEFORE persistence
            import secrets
            activation_token = secrets.token_urlsafe(32)
            activation_expires = datetime.now(timezone.utc) + timedelta(
                hours=settings.ACTIVATION_TOKEN_EXPIRE_HOURS
            )

            # Create User record
            temp_password = generate_temp_password()
            password_hash = await hash_password_async(temp_password)
            full_name = app.first_name.strip() + " " + app.last_name.strip()
            
            from app.models.user import UserRole
            user = await self.auth_repo.create_user(
                name=full_name,
                email=company_email,
                phone=app.phone,
                password_hash=password_hash,
                role=UserRole.EMPLOYEE,
                is_active=False,
                is_verified=False,
                must_change_password=True,
                email_verification_token=activation_token,
                email_verification_expires_at=activation_expires,
            )

            # Get joining date from offer
            offer = await self.repo.get_offer_by_application_id(app_uuid)
            joining_date = offer.joining_date if offer else date.today()

            # Create Employee profile record
            emp_kwargs = {
                "user_id": user.id,
                "employee_id": employee_id,
                "first_name": app.first_name.strip(),
                "last_name": app.last_name.strip(),
                "personal_email": app.email.lower(),
                "company_email": company_email,
                "phone": app.phone,
                "department": app.job.department,
                "designation": app.job.designation,
                "joining_date": joining_date,
                "employment_type": app.job.employment_type,
                "employment_status": "PROBATION",
                "status": "INVITED",
                "activation_token": activation_token,
                "activation_token_expires_at": activation_expires,
                "invited_at": datetime.now(timezone.utc),
                "invited_by": user_id,
                "created_by": user_id,
            }
            new_emp = await self.employee_repo.create_employee(**emp_kwargs)

            # Seed onboarding steps
            from app.models.employee_onboarding import EmployeeOnboarding
            onboarding_steps = [
                "Submit Address Verification Docs",
                "Submit Education Certificates",
                "Submit Prior Work Experience Docs",
                "Sign Code of Conduct",
                "Setup Bank Account Details",
            ]
            for i, step_name in enumerate(onboarding_steps):
                step = EmployeeOnboarding(
                    employee_id=new_emp.id,
                    step_name=step_name,
                    step_order=i,
                    status="PENDING",
                )
                self.session.add(step)

            # Shift application status
            await self.repo.update_application_status(app_uuid, "EMPLOYEE_CREATED")

            await self.session.commit()

            # Send welcoming & activation credentials with EXACT matching token
            activation_url = f"{settings.FRONTEND_BASE_URL}/employee/activate?token={activation_token}"
            try:
                await self.email_service.send_employee_activation_email(
                    email=company_email,
                    name=app.first_name,
                    employee_id=employee_id,
                    activation_url=activation_url,
                    temp_password=temp_password,
                    expiry_hours=settings.ACTIVATION_TOKEN_EXPIRE_HOURS,
                )
            except Exception as mail_exc:
                logger.error("convert_candidate_to_employee: email delivery failed | exc=%s", str(mail_exc))

        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("convert_candidate_to_employee: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Candidate / Talent Pool
    # ------------------------------------------------------------------

    async def create_candidate(self, payload: CandidateCreate) -> CandidateResponse:
        try:
            cand_data = payload.model_dump()
            cand = await self.repo.create_candidate(**cand_data)
            await self.session.commit()
            return CandidateResponse.model_validate(cand)
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("create_candidate: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def _recalculate_candidate_ats_score(self, candidate: Any) -> dict[str, Any]:
        """Recalculate dynamic ATS score on the fly and optionally save to DB if resume document exists."""
        from app.models.ai_recruitment import AIResumeDocument, CandidateMatchScore
        from app.models.recruitment import JobSkill, Application
        from app.services.ats_scoring_service import ATSScoringService

        # Get latest resume doc
        resume_stmt = select(AIResumeDocument).where(AIResumeDocument.candidate_id == candidate.id).order_by(AIResumeDocument.created_at.desc())
        resume_res = await self.session.execute(resume_stmt)
        resume = resume_res.scalars().first()

        parsed_data = resume.parsed_data if (resume and resume.parsed_data) else {}
        
        # Prepare candidate data
        candidate_data = {
            "candidate_name": f"{candidate.first_name} {candidate.last_name}".strip(),
            "email": candidate.email,
            "phone": candidate.phone,
            "skills": candidate.skills or parsed_data.get("skills") or [],
            "total_experience_years": float(candidate.years_experience) if candidate.years_experience is not None else (parsed_data.get("total_experience_years") or 0.0),
            "current_designation": candidate.current_role or parsed_data.get("current_designation") or "",
            "education": parsed_data.get("education") or [],
            "projects": parsed_data.get("projects") or [],
            "certifications": parsed_data.get("certifications") or [],
            "summary": candidate.summary or parsed_data.get("summary") or "",
            "raw_text": resume.raw_text if resume else "",
        }

        # Find latest application and job via explicit database query to prevent lazy loading issues
        from sqlalchemy.orm import selectinload
        app_stmt = select(Application).options(selectinload(Application.job)).where(Application.candidate_id == candidate.id).order_by(Application.created_at.desc())
        app_res = await self.session.execute(app_stmt)
        latest_app = app_res.scalars().first()

        job_data = {
            "title": "Target Role",
            "job_description": "",
            "min_experience": 0.0,
            "skills": [],
        }

        job = None
        job_exists = False
        if latest_app:
            job = latest_app.job
            if job:
                job_exists = True
                job_skills_stmt = select(JobSkill).where(JobSkill.job_id == job.id)
                job_skills_res = await self.session.execute(job_skills_stmt)
                job_skills = [s.skill_name for s in job_skills_res.scalars().all()]
                job_data = {
                    "title": job.title,
                    "job_description": job.job_description or "",
                    "min_experience": float(job.min_experience or 0.0),
                    "skills": job_skills,
                }

        # Calculate score using the engine
        ats_service = ATSScoringService()
        ats_res = ats_service.calculate_ats_score(candidate_data, job_data)

        # Determine a valid job_id for the FK constraint
        target_job_id = None
        if job_exists and job:
            target_job_id = job.id
        else:
            from app.models.recruitment import Job
            any_job_stmt = select(Job.id).limit(1)
            any_job_res = await self.session.execute(any_job_stmt)
            target_job_id = any_job_res.scalar()

        # If resume and a valid job exist, persist to CandidateMatchScore
        if resume and target_job_id:
            score_stmt = select(CandidateMatchScore).where(
                CandidateMatchScore.resume_document_id == resume.id
            )
            score_res = await self.session.execute(score_stmt)
            score_record = score_res.scalar_one_or_none()

            if not score_record:
                score_record = CandidateMatchScore(
                    resume_document_id=resume.id,
                    job_id=target_job_id,
                    candidate_id=candidate.id,
                )
                self.session.add(score_record)
            else:
                # Make sure job_id is updated to target_job_id to satisfy FK
                score_record.job_id = target_job_id

            score_record.overall_match_score = ats_res["overall_ats_score"] / 100.0 if ats_res["overall_ats_score"] > 1.0 else ats_res["overall_ats_score"]
            score_record.skill_match_score = ats_res["skill_match_score"] / 100.0
            score_record.experience_match_score = ats_res["experience_match_score"] / 100.0
            score_record.education_match_score = ats_res["education_match_score"] / 100.0
            score_record.domain_match_score = ats_res.get("keyword_match_score", 0.0) / 100.0
            score_record.industry_match_score = ats_res.get("projects_score", 0.0) / 100.0
            score_record.location_match_score = ats_res.get("certifications_score", 0.0) / 100.0
            score_record.salary_match_score = ats_res.get("resume_quality_score", 0.0) / 100.0
            score_record.availability_score = ats_res.get("job_match", 0.0) / 100.0
            score_record.matching_skills = ats_res["matched_skills"]
            score_record.missing_skills = ats_res["missing_skills"]
            score_record.extra_skills = ats_res["extra_skills"]
            score_record.analysis_data = {
                "ats_breakdown": ats_res,
                "score_breakdown": ats_res.get("score_breakdown", {}),
                "recommendations": ats_res.get("recommendations", []),
            }
            score_record.recommendation = "SHORTLIST" if ats_res["overall_ats_score"] >= 75 else "REVIEW"
            await self.session.commit()

        return ats_res

    async def get_candidate(self, candidate_uuid: uuid.UUID) -> CandidateResponse:
        cand = await self.repo.get_candidate_by_id(candidate_uuid)
        if not cand:
            raise AppException(message="Candidate profile not found.", status_code=status.HTTP_404_NOT_FOUND)
        
        # Enrich candidate fields from application if null
        if cand.applications:
            sorted_apps = sorted(cand.applications, key=lambda a: a.created_at or datetime.min, reverse=True)
            latest_app = sorted_apps[0]
            if not cand.current_company and latest_app.current_company:
                cand.current_company = latest_app.current_company
            if not cand.current_role and latest_app.current_designation:
                cand.current_role = latest_app.current_designation
            if not cand.expected_salary and latest_app.expected_ctc:
                cand.expected_salary = latest_app.expected_ctc
            if not cand.summary:
                job_name = latest_app.job.title if latest_app.job else "Target Role"
                cand.summary = f"Candidate applied for {job_name} with {cand.years_experience} years of experience."
            if not cand.skills:
                cand.skills = [s for s in [latest_app.current_designation, latest_app.highest_qualification] if s]
            if not cand.tags:
                cand.tags = [t for t in ["Applicant", latest_app.status] if t]

        # Fetch dynamic AI matching scores if they exist
        from app.models.ai_recruitment import CandidateMatchScore
        from sqlalchemy import select
        score_res = await self.session.execute(
            select(CandidateMatchScore)
            .where(CandidateMatchScore.candidate_id == candidate_uuid)
            .order_by(CandidateMatchScore.overall_match_score.desc())
            .limit(1)
        )
        score_record = score_res.scalar_one_or_none()
        if score_record:
            score_val = score_record.overall_match_score
            cand.ats_score = int(score_val * 100) if score_val <= 1.0 else int(score_val)
            skill_val = score_record.skill_match_score
            cand.job_match = int(skill_val * 100) if skill_val <= 1.0 else int(skill_val)
        else:
            # Dynamic calculation on-the-fly
            ats_res = await self._recalculate_candidate_ats_score(cand)
            cand.ats_score = int(ats_res["overall_ats_score"])
            cand.job_match = int(ats_res["job_match"])

        return CandidateResponse.model_validate(cand)

    async def list_candidates(
        self,
        is_talent_pool: bool | None,
        search: str | None,
        tag: str | None,
        page: int,
        limit: int,
        company_id: uuid.UUID | None = None,
    ) -> dict:
        try:
            offset = (page - 1) * limit
            cands = await self.repo.list_candidates(
                is_talent_pool=is_talent_pool,
                search=search,
                tag=tag,
                limit=limit,
                offset=offset,
                company_id=company_id,
            )
            total = await self.repo.count_candidates(
                is_talent_pool=is_talent_pool,
                search=search,
                tag=tag,
                company_id=company_id,
            )

            # Bulk load match scores for the page of candidates
            from app.models.ai_recruitment import CandidateMatchScore
            from app.models.recruitment import Application
            from sqlalchemy import select, or_
            from sqlalchemy.orm import selectinload

            cand_ids = [c.id for c in cands]
            score_res = await self.session.execute(
                select(CandidateMatchScore).where(CandidateMatchScore.candidate_id.in_(cand_ids))
            )
            scores = score_res.scalars().all()
            
            # Map: candidate_id -> best matching score record
            score_map: dict = {}
            for s in scores:
                existing = score_map.get(s.candidate_id)
                if existing is None or s.overall_match_score > existing.overall_match_score:
                    score_map[s.candidate_id] = s
            
            for c in cands:
                best = score_map.get(c.id)
                if best is not None:
                    score_val = best.overall_match_score
                    c.ats_score = int(score_val * 100) if score_val <= 1.0 else int(score_val)
                    skill_val = best.skill_match_score
                    c.job_match = int(skill_val * 100) if skill_val <= 1.0 else int(skill_val)
                else:
                    # Dynamic calculation on-the-fly
                    ats_res = await self._recalculate_candidate_ats_score(c)
                    c.ats_score = int(ats_res["overall_ats_score"])
                    c.job_match = int(ats_res["job_match"])

            items = []
            for c in cands:
                cand_dict = CandidateResponse.model_validate(c).model_dump(mode="json")
                cand_dict["candidate_id"] = c.id
                cand_dict["name"] = f"{c.first_name} {c.last_name}".strip()
                cand_dict["application_id"] = None
                cand_dict["job_id"] = None
                cand_dict["job_title"] = None
                cand_dict["status"] = "APPLIED"

                latest_app = None
                if c.applications:
                    sorted_apps = sorted(c.applications, key=lambda a: a.created_at or datetime.min, reverse=True)
                    latest_app = sorted_apps[0]
                elif c.email:
                    app_res = await self.session.execute(
                        select(Application)
                        .options(selectinload(Application.job))
                        .where(Application.email.ilike(c.email.strip()))
                        .order_by(Application.created_at.desc())
                        .limit(1)
                    )
                    latest_app = app_res.scalar_one_or_none()

                if latest_app:
                    cand_dict["application_id"] = latest_app.id
                    cand_dict["job_id"] = latest_app.job_id
                    cand_dict["job_title"] = latest_app.job.title if latest_app.job else None
                    cand_dict["status"] = latest_app.status

                items.append(cand_dict)

            pages = math.ceil(total / limit) if limit > 0 else 0
            return {"items": items, "total": total, "page": page, "limit": limit, "pages": pages}
        except SQLAlchemyError as exc:
            logger.exception("list_candidates: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def update_candidate(self, candidate_uuid: uuid.UUID, payload: CandidateUpdate) -> CandidateResponse:
        try:
            cand_data = {k: v for k, v in payload.model_dump().items() if v is not None}
            await self.repo.update_candidate(candidate_uuid, **cand_data)
            await self.session.commit()
            cand = await self.repo.get_candidate_by_id(candidate_uuid)
            return CandidateResponse.model_validate(cand)
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_candidate: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def delete_candidate(self, candidate_uuid: uuid.UUID) -> None:
        try:
            await self.repo.delete_candidate(candidate_uuid)
            await self.session.commit()
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_interview_feedback: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def screen_candidate_resume_task(self, application_id, candidate_id, job_id,
                                           resume_path, resume_name, file_size):
        from app.services.recruitment_screening import screen_application
        from app.models.recruitment import Application
        application = await self.session.scalar(select(Application).where(Application.id == application_id))
        if not application or not application.company_id:
            raise ValueError("Verified application company is required")
        return await screen_application(application_id, application.company_id, candidate_id, job_id)

    async def match_candidate_against_jobs_task(
        self,
        candidate_id: uuid.UUID,
        doc_id: uuid.UUID,
        raw_text: str,
        candidate_metadata: dict,
    ) -> None:
        """Background worker that matches a candidate against all published jobs."""
        from app.db.database import AsyncSessionLocal
        from app.models.recruitment import Job
        from app.models.ai_recruitment import CandidateMatchScore
        from app.agents.candidate_matcher import CandidateMatcherAgent
        from app.llm.client import get_llm_client
        from sqlalchemy import select
        import logging

        logger = logging.getLogger(__name__)
        logger.info("Starting background AI job matching for candidate_id=%s", candidate_id)

        async with AsyncSessionLocal() as session:
            try:
                # 1. Fetch all published/active jobs
                jobs_res = await session.execute(select(Job).where(Job.status == "PUBLISHED"))
                jobs = jobs_res.scalars().all()
                if not jobs:
                    logger.info("No published jobs found to match candidate_id=%s", candidate_id)
                    return

                llm = get_llm_client()
                matcher = CandidateMatcherAgent(llm_client=llm)

                for job in jobs:
                    # Check if match score already exists for this candidate/job combination
                    existing_res = await session.execute(
                        select(CandidateMatchScore)
                        .where(CandidateMatchScore.candidate_id == candidate_id)
                        .where(CandidateMatchScore.job_id == job.id)
                    )
                    if existing_res.scalar_one_or_none():
                        logger.info("Match score already exists for candidate_id=%s, job_id=%s. Skipping.", candidate_id, job.id)
                        continue

                    jd_text = job.job_description or ""
                    if job.requirements:
                        jd_text += "\n\nRequirements:\n" + job.requirements
                    if job.responsibilities:
                        jd_text += "\n\nResponsibilities:\n" + job.responsibilities

                    # Match
                    result = await matcher.match(
                        resume_text=raw_text,
                        jd_text=jd_text,
                        candidate_metadata=candidate_metadata,
                    )

                    # Save Match Score
                    score_record = CandidateMatchScore(
                        resume_document_id=doc_id,
                        job_id=job.id,
                        candidate_id=candidate_id,
                        overall_match_score=result.overall_match_score,
                        skill_match_score=result.skill_match_score,
                        experience_match_score=result.experience_match_score,
                        education_match_score=result.education_match_score,
                        domain_match_score=result.domain_match_score,
                        industry_match_score=result.industry_match_score,
                        location_match_score=result.location_match_score,
                        salary_match_score=result.salary_match_score,
                        availability_score=result.availability_score,
                        ai_confidence_score=result.ai_confidence_score,
                        matching_skills=result.matching_skills,
                        missing_skills=result.missing_skills,
                        extra_skills=result.extra_skills,
                        recommendation="HIRE" if result.overall_match_score >= 0.75 else "REJECT" if result.overall_match_score < 0.4 else "REVIEW",
                    )
                    session.add(score_record)

                await session.commit()
                logger.info("Auto job matching completed for candidate_id=%s", candidate_id)
            except Exception as e:
                logger.exception("Error during auto job matching task: %s", str(e))

    # ------------------------------------------------------------------
    # Job Requisitions
    # ------------------------------------------------------------------

    async def create_requisition(self, user_id: uuid.UUID, payload: JobRequisitionCreate) -> JobRequisitionResponse:
        try:
            req_data = payload.model_dump()
            req_data["requested_by"] = user_id
            req_data["status"] = "PENDING"
            req = await self.repo.create_requisition(**req_data)
            await self.session.commit()
            full_req = await self.repo.get_requisition_by_id(req.id)
            return JobRequisitionResponse.model_validate(full_req)
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("create_requisition: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_requisition(self, req_uuid: uuid.UUID) -> JobRequisitionResponse:
        req = await self.repo.get_requisition_by_id(req_uuid)
        if not req:
            raise AppException(message="Requisition not found.", status_code=status.HTTP_404_NOT_FOUND)
        return JobRequisitionResponse.model_validate(req)

    async def list_requisitions(self, status: str | None, page: int, limit: int) -> dict:
        try:
            offset = (page - 1) * limit
            reqs = await self.repo.list_requisitions(status=status, limit=limit, offset=offset)
            total = await self.repo.count_requisitions(status=status)
            items = [JobRequisitionResponse.model_validate(r) for r in reqs]
            pages = math.ceil(total / limit) if limit > 0 else 0
            return {"items": items, "total": total, "page": page, "limit": limit, "pages": pages}
        except SQLAlchemyError as exc:
            logger.exception("list_requisitions: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def approve_requisition(self, user_id: uuid.UUID, req_uuid: uuid.UUID, approve: bool, location: str | None = None, employment_type: str = "FULL_TIME") -> JobRequisitionResponse:
        try:
            new_status = "APPROVED" if approve else "REJECTED"
            await self.repo.update_requisition_status(req_uuid, new_status, approved_by=user_id)
            
            # If approved, automatically promote/convert it to a published or draft Job posting!
            req = await self.repo.get_requisition_by_id(req_uuid)
            if approve:
                if not location:
                    raise AppException(message="Location is required to create a job from an approved requisition.", status_code=status.HTTP_400_BAD_REQUEST)
                
                # Create Job from Requisition within a transaction
                slug = await generate_job_slug(req.title, self.repo)
                await self.repo.create_job(
                    title=req.title,
                    slug=slug,
                    department=req.department,
                    designation=req.title,
                    employment_type=employment_type,
                    vacancies=req.vacancies,
                    min_experience=req.min_experience,
                    max_experience=req.max_experience,
                    min_salary=req.min_salary,
                    max_salary=req.max_salary,
                    location=location,
                    job_description=req.description,
                    status="DRAFT",
                    created_by=user_id,
                )
            await self.session.commit()
            return JobRequisitionResponse.model_validate(req)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("approve_requisition: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Vendors
    # ------------------------------------------------------------------

    async def create_vendor(self, payload: RecruitmentVendorCreate) -> RecruitmentVendorResponse:
        try:
            vendor = await self.repo.create_vendor(**payload.model_dump())
            await self.session.commit()
            return RecruitmentVendorResponse.model_validate(vendor)
        except SQLAlchemyError as exc:
            await self.session.rollback()
            raise DatabaseException() from exc

    async def get_vendor(self, vendor_uuid: uuid.UUID) -> RecruitmentVendorResponse:
        vendor = await self.repo.get_vendor_by_id(vendor_uuid)
        if not vendor:
            raise AppException(message="Vendor not found.", status_code=status.HTTP_404_NOT_FOUND)
        return RecruitmentVendorResponse.model_validate(vendor)

    async def list_vendors(self, page: int, limit: int) -> dict:
        try:
            offset = (page - 1) * limit
            vendors = await self.repo.list_vendors(limit=limit, offset=offset)
            total = await self.repo.count_vendors()
            items = [RecruitmentVendorResponse.model_validate(v) for v in vendors]
            pages = math.ceil(total / limit) if limit > 0 else 0
            return {"items": items, "total": total, "page": page, "limit": limit, "pages": pages}
        except SQLAlchemyError as exc:
            raise DatabaseException() from exc

    async def update_vendor(self, vendor_uuid: uuid.UUID, payload: RecruitmentVendorUpdate) -> RecruitmentVendorResponse:
        try:
            await self.repo.update_vendor(vendor_uuid, **{k: v for k, v in payload.model_dump().items() if v is not None})
            await self.session.commit()
            vendor = await self.repo.get_vendor_by_id(vendor_uuid)
            return RecruitmentVendorResponse.model_validate(vendor)
        except SQLAlchemyError as exc:
            await self.session.rollback()
            raise DatabaseException() from exc

    async def delete_vendor(self, vendor_uuid: uuid.UUID) -> None:
        try:
            await self.repo.delete_vendor(vendor_uuid)
            await self.session.commit()
        except SQLAlchemyError as exc:
            await self.session.rollback()
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # CRM Notes
    # ------------------------------------------------------------------

    async def create_crm_note(self, user_id: uuid.UUID, payload: CandidateCrmNoteCreate) -> CandidateCrmNoteResponse:
        try:
            note_data = payload.model_dump()
            note_data["author_id"] = user_id
            note = await self.repo.create_crm_note(**note_data)
            await self.session.commit()
            
            # Fetch complete note details
            from app.models.recruitment import CandidateCrmNote
            from sqlalchemy import select
            from sqlalchemy.orm import selectinload
            result = await self.session.execute(
                select(CandidateCrmNote).where(CandidateCrmNote.id == note.id).options(selectinload(CandidateCrmNote.author))
            )
            return CandidateCrmNoteResponse.model_validate(result.scalar_one())
        except SQLAlchemyError as exc:
            await self.session.rollback()
            raise DatabaseException() from exc

    async def list_crm_notes(self, candidate_uuid: uuid.UUID) -> list[CandidateCrmNoteResponse]:
        notes = await self.repo.list_crm_notes_for_candidate(candidate_uuid)
        return [CandidateCrmNoteResponse.model_validate(n) for n in notes]

    # ------------------------------------------------------------------
    # Referrals
    # ------------------------------------------------------------------

    def _serialize_referral(self, ref) -> CandidateReferralResponse:
        cand = getattr(ref, "candidate", None)
        emp = getattr(ref, "employee", None)
        job = getattr(ref, "job", None)
        c_name = getattr(ref, "candidate_name", None) or (
            f"{getattr(cand, 'first_name', '')} {getattr(cand, 'last_name', '')}".strip() if cand else None
        )
        c_email = getattr(ref, "candidate_email", None) or getattr(cand, "email", None)
        c_phone = getattr(ref, "candidate_phone", None) or getattr(cand, "phone", None)
        e_name = (
            f"{getattr(emp, 'first_name', '')} {getattr(emp, 'last_name', '')}".strip()
            if emp
            else None
        )
        return CandidateReferralResponse(
            id=ref.id,
            company_id=getattr(ref, "company_id", None),
            candidate_id=ref.candidate_id,
            employee_id=ref.employee_id,
            job_id=ref.job_id,
            application_id=getattr(ref, "application_id", None),
            referral_code=getattr(ref, "referral_code", None),
            candidate_name=c_name,
            candidate_email=c_email,
            candidate_phone=c_phone,
            job_title=getattr(job, "title", None),
            employee_name=e_name,
            employee_department=getattr(emp, "department", None),
            notes=getattr(ref, "notes", None),
            status=ref.status,
            reward_amount=ref.reward_amount,
            reward_status=ref.reward_status,
            bonus_eligible=bool(getattr(ref, "bonus_eligible", True)),
            created_at=ref.created_at,
        )

    async def _resolve_employee_for_user(self, user_id: uuid.UUID, company_id: uuid.UUID):
        from app.models.employee import Employee
        stmt = select(Employee).where(
            Employee.user_id == user_id,
            Employee.company_id == company_id,
            Employee.is_deleted == False,  # noqa: E712
        )
        res = await self.session.execute(stmt)
        emp = res.scalar_one_or_none()
        if not emp:
            raise AppException(
                message="Employee profile not found for this account.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        return emp

    async def create_referral(
        self,
        payload: CandidateReferralCreate,
        company_id: uuid.UUID | None = None,
    ) -> CandidateReferralResponse:
        try:
            if not payload.candidate_id or not payload.employee_id:
                raise AppException(
                    message="candidate_id and employee_id are required.",
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )
            data = payload.model_dump()
            if company_id:
                data["company_id"] = company_id
            if data.get("reward_amount") is None:
                if payload.job_id:
                    job = await self.repo.get_job_by_id(payload.job_id, company_id=company_id)
                    data["reward_amount"] = job.referral_bonus_amount if job and job.referral_bonus_amount is not None else 0
                else:
                    data["reward_amount"] = 0
            # Prevent self-referral and duplicate referral on same job
            from app.models.employee import Employee
            emp_res = await self.session.execute(select(Employee).where(Employee.id == payload.employee_id))
            emp = emp_res.scalar_one_or_none()
            cand = await self.repo.get_candidate_by_id(payload.candidate_id)
            if emp and cand:
                c_email = (cand.email or "").lower().strip()
                if c_email and c_email in {
                    (emp.personal_email or "").lower().strip(),
                    (emp.company_email or "").lower().strip(),
                }:
                    raise AppException(message="Employees cannot refer themselves.", status_code=status.HTTP_400_BAD_REQUEST)
                data.setdefault("candidate_name", f"{cand.first_name} {cand.last_name}".strip())
                data.setdefault("candidate_email", c_email)
                data.setdefault("candidate_phone", cand.phone)
                if payload.job_id:
                    dup = await self.repo.get_referral_by_job_and_email(payload.job_id, c_email)
                    if dup:
                        raise ConflictException(message="This candidate has already been referred for this position.")

            ref = await self.repo.create_referral(**data)
            await self.session.commit()
            full_ref = await self.repo.get_referral_by_id(ref.id)
            return self._serialize_referral(full_ref)
        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            raise DatabaseException() from exc

    async def list_referrals(
        self,
        page: int,
        limit: int,
        company_id: uuid.UUID | None = None,
        employee_id: uuid.UUID | None = None,
    ) -> dict:
        try:
            offset = (page - 1) * limit
            refs = await self.repo.list_referrals(limit=limit, offset=offset, company_id=company_id, employee_id=employee_id)
            total = await self.repo.count_referrals(company_id=company_id, employee_id=employee_id)
            items = [self._serialize_referral(r) for r in refs]
            pages = math.ceil(total / limit) if limit > 0 else 0
            return {"items": items, "total": total, "page": page, "limit": limit, "pages": pages}
        except SQLAlchemyError as exc:
            raise DatabaseException() from exc

    async def update_referral_status(
        self,
        referral_uuid: uuid.UUID,
        status_val: str,
        reward_status: str | None = None,
        company_id: uuid.UUID | None = None,
    ) -> CandidateReferralResponse:
        try:
            ref_existing = await self.repo.get_referral_by_id(referral_uuid)
            if not ref_existing or (company_id and ref_existing.company_id and ref_existing.company_id != company_id):
                raise AppException(message="Referral not found.", status_code=status.HTTP_404_NOT_FOUND)
            bonus_eligible = None
            if status_val.upper() == "REJECTED":
                bonus_eligible = False
            elif status_val.upper() == "HIRED":
                bonus_eligible = True
            await self.repo.update_referral_status(
                referral_uuid,
                status_val,
                reward_status,
                bonus_eligible=bonus_eligible,
                company_id=company_id,
            )
            await self.session.commit()
            ref = await self.repo.get_referral_by_id(referral_uuid)
            return self._serialize_referral(ref)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            raise DatabaseException() from exc

    async def list_referral_jobs_for_employee(self, company_id: uuid.UUID) -> list[dict]:
        jobs = await self.repo.list_jobs(
            status="PUBLISHED",
            company_id=company_id,
            exclude_expired=True,
            referral_only=True,
            limit=100,
        )
        return [
            {
                "id": str(j.id),
                "title": j.title,
                "category": j.category,
                "department": j.department,
                "location": j.location,
                "work_mode": j.work_mode,
                "employment_type": j.employment_type,
                "experience_level": j.experience_level,
                "currency": j.currency,
                "referral_enabled": bool(j.referral_enabled),
                "referral_bonus_amount": float(j.referral_bonus_amount) if j.referral_bonus_amount is not None else None,
                "referral_deadline": j.referral_deadline.isoformat() if j.referral_deadline else None,
                "referral_eligibility": j.referral_eligibility,
                "referral_instructions": j.referral_instructions,
                "application_deadline": j.application_deadline.isoformat() if j.application_deadline else None,
            }
            for j in jobs
        ]

    async def get_or_create_employee_referral_link(
        self,
        user_id: uuid.UUID,
        company_id: uuid.UUID,
        job_id: uuid.UUID,
    ) -> EmployeeReferralLinkResponse:
        emp = await self._resolve_employee_for_user(user_id, company_id)
        job = await self.repo.get_job_by_id(job_id, company_id=company_id)
        if not job or job.status != "PUBLISHED":
            raise AppException(message="Job posting is not available for referrals.", status_code=status.HTTP_404_NOT_FOUND)
        if not job.referral_enabled:
            raise AppException(message="Employee referrals are not enabled for this position.", status_code=status.HTTP_400_BAD_REQUEST)
        if job.referral_deadline and job.referral_deadline < date.today():
            raise AppException(message="The referral window for this position has closed.", status_code=status.HTTP_400_BAD_REQUEST)

        # Check company eligibility policy if configured cleanly
        public_chan = await self._ensure_publish_channels_for_job(job, activate=True)
        ukey = public_chan.unique_key if public_chan and public_chan.unique_key else job.slug

        stmt = select(EmployeeReferralLink).where(
            EmployeeReferralLink.employee_id == emp.id,
            EmployeeReferralLink.job_id == job.id,
        )
        res = await self.session.execute(stmt)
        link_row = res.scalar_one_or_none()
        if not link_row:
            link_row = EmployeeReferralLink(
                company_id=company_id,
                employee_id=emp.id,
                job_id=job.id,
                referral_code=f"ref_{uuid.uuid4().hex[:12]}",
                is_active=True,
            )
            self.session.add(link_row)
            await self.session.commit()
            await self.session.refresh(link_row)
        else:
            await self.session.commit()

        referral_url = f"{resolve_public_frontend_base()}/jobs/apply/{ukey}?ref={link_row.referral_code}"
        return EmployeeReferralLinkResponse(
            job_id=job.id,
            job_title=job.title,
            referral_code=link_row.referral_code,
            referral_url=referral_url,
            referral_bonus_amount=job.referral_bonus_amount,
            referral_deadline=job.referral_deadline,
            referral_eligibility=job.referral_eligibility,
            referral_instructions=job.referral_instructions,
        )

    async def submit_employee_referral(
        self,
        user_id: uuid.UUID,
        company_id: uuid.UUID,
        payload: EmployeeReferralSubmitRequest,
    ) -> CandidateReferralResponse:
        emp = await self._resolve_employee_for_user(user_id, company_id)
        job = await self.repo.get_job_by_id(payload.job_id, company_id=company_id)
        if not job or job.status != "PUBLISHED":
            raise AppException(message="Published referral job not found.", status_code=status.HTTP_404_NOT_FOUND)
        if not job.referral_enabled:
            raise AppException(message="Employee referrals are disabled for this job.", status_code=status.HTTP_400_BAD_REQUEST)
        if job.referral_deadline and job.referral_deadline < date.today():
            raise AppException(message="The referral deadline for this job has passed.", status_code=status.HTTP_400_BAD_REQUEST)

        norm_email = str(payload.candidate_email).lower().strip()
        if norm_email in {
            (emp.personal_email or "").lower().strip(),
            (emp.company_email or "").lower().strip(),
        }:
            raise AppException(message="Self-referrals are not permitted.", status_code=status.HTTP_400_BAD_REQUEST)

        existing_ref = await self.repo.get_referral_by_job_and_email(job.id, norm_email)
        if existing_ref:
            raise ConflictException(message="This candidate has already been referred for this position.")

        existing_app = await self.repo.get_application_by_job_and_email(job.id, norm_email)
        if existing_app:
            raise ConflictException(message="This candidate has already applied directly for this position.")

        parts = payload.candidate_name.strip().split(None, 1)
        first_name = parts[0]
        last_name = parts[1] if len(parts) > 1 else ""

        candidate = await self.repo.get_candidate_by_email_and_company(norm_email, company_id)
        if not candidate:
            candidate = await self.repo.create_candidate(
                first_name=first_name,
                last_name=last_name,
                email=norm_email,
                phone=payload.candidate_phone.strip(),
                location=job.location,
                years_experience=0,
                source="Employee Referral",
                is_talent_pool=False,
                company_id=company_id,
            )

        link_resp = await self.get_or_create_employee_referral_link(user_id, company_id, job.id)

        ref = await self.repo.create_referral(
            company_id=company_id,
            candidate_id=candidate.id,
            employee_id=emp.id,
            job_id=job.id,
            referral_code=link_resp.referral_code,
            candidate_name=payload.candidate_name.strip(),
            candidate_email=norm_email,
            candidate_phone=payload.candidate_phone.strip(),
            notes=payload.notes,
            status="SUBMITTED",
            reward_amount=job.referral_bonus_amount or 0,
            reward_status="PENDING",
            bonus_eligible=True,
        )
        await self.session.commit()
        full_ref = await self.repo.get_referral_by_id(ref.id)
        return self._serialize_referral(full_ref)

    async def list_my_referrals(
        self,
        user_id: uuid.UUID,
        company_id: uuid.UUID,
        page: int = 1,
        limit: int = 50,
    ) -> dict:
        emp = await self._resolve_employee_for_user(user_id, company_id)
        return await self.list_referrals(page=page, limit=limit, company_id=company_id, employee_id=emp.id)

    # ------------------------------------------------------------------
    # Scorecards
    # ------------------------------------------------------------------

    async def create_scorecard_template(self, payload: ScorecardTemplateCreate) -> ScorecardTemplateResponse:
        try:
            tpl = await self.repo.create_scorecard_template(**payload.model_dump())
            await self.session.commit()
            return ScorecardTemplateResponse.model_validate(tpl)
        except SQLAlchemyError as exc:
            await self.session.rollback()
            raise DatabaseException() from exc

    async def list_scorecard_templates(self, department: str | None = None) -> list[ScorecardTemplateResponse]:
        templates = await self.repo.list_scorecard_templates(department)
        return [ScorecardTemplateResponse.model_validate(t) for t in templates]

    async def submit_scorecard(self, user_id: uuid.UUID, payload: ScorecardSubmissionCreate) -> ScorecardSubmissionResponse:
        try:
            data = payload.model_dump()
            data["submitted_by"] = user_id
            submission = await self.repo.create_scorecard_submission(**data)
            await self.session.commit()
            
            # Fetch complete submission details
            from app.models.recruitment import ScorecardSubmission
            from sqlalchemy import select
            from sqlalchemy.orm import selectinload
            result = await self.session.execute(
                select(ScorecardSubmission).where(ScorecardSubmission.id == submission.id).options(selectinload(ScorecardSubmission.submitter))
            )
            return ScorecardSubmissionResponse.model_validate(result.scalar_one())
        except SQLAlchemyError as exc:
            await self.session.rollback()
            raise DatabaseException() from exc

    async def get_scorecards_for_round(self, round_uuid: uuid.UUID) -> list[ScorecardSubmissionResponse]:
        subs = await self.repo.get_scorecard_submissions_for_round(round_uuid)
        return [ScorecardSubmissionResponse.model_validate(s) for s in subs]

    # ------------------------------------------------------------------
    # Automation Rule Execution
    # ------------------------------------------------------------------

    async def create_automation_rule(self, payload: RecruitmentAutomationRuleCreate) -> RecruitmentAutomationRuleResponse:
        try:
            rule = await self.repo.create_automation_rule(**payload.model_dump())
            await self.session.commit()
            return RecruitmentAutomationRuleResponse.model_validate(rule)
        except SQLAlchemyError as exc:
            await self.session.rollback()
            raise DatabaseException() from exc

    async def list_automation_rules(self, active_only: bool) -> list[RecruitmentAutomationRuleResponse]:
        rules = await self.repo.list_automation_rules(active_only)
        return [RecruitmentAutomationRuleResponse.model_validate(r) for r in rules]

    # ------------------------------------------------------------------
    # Notifications Feed
    # ------------------------------------------------------------------

    async def list_notifications(self, user_uuid: uuid.UUID, limit: int = 50) -> list[RecruitmentNotificationResponse]:
        notifs = await self.repo.list_recruitment_notifications(user_uuid, limit)
        return [RecruitmentNotificationResponse.model_validate(n) for n in notifs]

    async def mark_notification_read(self, notif_uuid: uuid.UUID) -> None:
        try:
            await self.repo.mark_notification_read(notif_uuid)
            await self.session.commit()
        except SQLAlchemyError as exc:
            await self.session.rollback()
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Offers Pagination
    # ------------------------------------------------------------------

    async def list_offers(self, page: int, limit: int) -> dict:
        try:
            offset = (page - 1) * limit
            offers = await self.repo.list_offers(limit=limit, offset=offset)
            total = await self.repo.count_offers()
            items = [OfferResponse.model_validate(o) for o in offers]
            pages = math.ceil(total / limit) if limit > 0 else 0
            return {"items": items, "total": total, "page": page, "limit": limit, "pages": pages}
        except SQLAlchemyError as exc:
            logger.exception("list_offers: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Recruitment Analytics Aggregations
    # ------------------------------------------------------------------

    async def get_recruitment_analytics(
        self,
        company_id: uuid.UUID | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        department: str | None = None,
        job_id: uuid.UUID | None = None,
    ) -> RecruitmentAnalyticsResponse:
        """Calculate complete recruitment metrics, pipeline stages, funnel conversions, and time-to-hire."""
        try:
            raw_data = await self.repo.get_recruitment_analytics_data(
                company_id=company_id,
                start_date=start_date,
                end_date=end_date,
                department=department,
                job_id=job_id,
            )

            job_row = raw_data["job_row"]
            req_row = raw_data["req_row"]
            status_map = raw_data["status_counts"]
            app_summary_row = raw_data["app_summary_row"]
            cand_row = raw_data["cand_row"]
            source_rows = raw_data["source_rows"]
            dept_rows = raw_data["dept_rows"]
            hired_rows = raw_data["hired_rows"]

            # 1. Job & Requisition Metrics
            jobs_metrics = JobAnalyticsMetrics(
                total_jobs=job_row.total_jobs or 0,
                active_jobs=job_row.active_jobs or 0,
                draft_jobs=job_row.draft_jobs or 0,
                closed_jobs=job_row.closed_jobs or 0,
                total_requisitions=req_row.total_requisitions or 0,
                active_requisitions=req_row.active_requisitions or 0,
                pending_requisitions=req_row.pending_requisitions or 0,
                closed_requisitions=req_row.closed_requisitions or 0,
                total_vacancies=int(job_row.total_vacancies or 0),
            )

            # 2. Pipeline Breakdown (current status distribution)
            applied_count = status_map.get("APPLIED", 0) + status_map.get("UNDER_REVIEW", 0)
            shortlisted_count = status_map.get("SHORTLISTED", 0)
            interviewed_count = (
                status_map.get("INTERVIEW_SCHEDULED", 0)
                + status_map.get("INTERVIEW_COMPLETED", 0)
                + status_map.get("SELECTED", 0)
            )
            offered_count = status_map.get("OFFER_SENT", 0)
            hired_count = status_map.get("OFFER_ACCEPTED", 0) + status_map.get("EMPLOYEE_CREATED", 0)
            rejected_count = status_map.get("REJECTED", 0) + status_map.get("OFFER_REJECTED", 0)

            pipeline = PipelineBreakdown(
                applied=applied_count,
                shortlisted=shortlisted_count,
                interviewed=interviewed_count,
                offered=offered_count,
                hired=hired_count,
                rejected=rejected_count,
            )

            # 3. Applicant volume metrics
            total_applications = app_summary_row.total_applications or 0
            unique_applicants = app_summary_row.unique_applicants or 0
            total_cands = max(cand_row.total_candidates or 0, unique_applicants)

            applicants_metrics = ApplicantAnalyticsMetrics(
                total_candidates=total_cands,
                total_applications=total_applications,
                talent_pool_candidates=cand_row.talent_pool_candidates or 0,
                applications_today=app_summary_row.applications_today or 0,
                applications_this_month=app_summary_row.applications_this_month or 0,
            )

            # 4. Funnel stages (cumulative progression)
            stage_applied = total_applications
            stage_shortlisted = shortlisted_count + interviewed_count + offered_count + hired_count
            stage_interview = interviewed_count + offered_count + hired_count
            stage_offer = offered_count + hired_count + status_map.get("OFFER_REJECTED", 0)
            stage_hired = hired_count

            # 5. Conversion rates & Time-to-Hire
            app_to_shortlist = round((stage_shortlisted / stage_applied * 100), 2) if stage_applied > 0 else 0.0
            shortlist_to_interview = round((stage_interview / stage_shortlisted * 100), 2) if stage_shortlisted > 0 else 0.0
            interview_to_offer = round((stage_offer / stage_interview * 100), 2) if stage_interview > 0 else 0.0
            offer_acceptance = round((stage_hired / stage_offer * 100), 2) if stage_offer > 0 else 0.0
            overall_hire_rate = round((stage_hired / stage_applied * 100), 2) if stage_applied > 0 else 0.0

            # Time to hire duration calculation
            durations = []
            for app_created, hired_at in hired_rows:
                if app_created and hired_at:
                    if hired_at.tzinfo is not None and app_created.tzinfo is None:
                        app_created = app_created.replace(tzinfo=hired_at.tzinfo)
                    elif app_created.tzinfo is not None and hired_at.tzinfo is None:
                        hired_at = hired_at.replace(tzinfo=app_created.tzinfo)
                    diff = (hired_at - app_created).total_seconds() / 86400.0
                    if diff >= 0:
                        durations.append(diff)
            avg_time_to_hire = round(sum(durations) / len(durations), 1) if durations else None

            conversion_rates = ConversionRates(
                application_to_shortlist_rate=app_to_shortlist,
                shortlist_to_interview_rate=shortlist_to_interview,
                interview_to_offer_rate=interview_to_offer,
                offer_acceptance_rate=offer_acceptance,
                overall_hire_rate=overall_hire_rate,
                avg_time_to_hire_days=avg_time_to_hire,
                avg_time_to_fill_days=avg_time_to_hire,
            )

            # 6. Funnel stage list for visualization
            funnel = [
                FunnelStage(stage="Applied", count=stage_applied, conversion_rate=100.0),
                FunnelStage(stage="Shortlisted", count=stage_shortlisted, conversion_rate=app_to_shortlist),
                FunnelStage(stage="Interview", count=stage_interview, conversion_rate=shortlist_to_interview),
                FunnelStage(stage="Offer", count=stage_offer, conversion_rate=interview_to_offer),
                FunnelStage(stage="Hired", count=stage_hired, conversion_rate=offer_acceptance),
                FunnelStage(
                    stage="Rejected",
                    count=rejected_count,
                    conversion_rate=round(rejected_count / stage_applied * 100, 2) if stage_applied > 0 else 0.0,
                ),
            ]

            # 7. Department breakdown
            department_breakdown = [
                DepartmentRecruitmentMetric(
                    department=row.department or "Unassigned",
                    total_jobs=row.total_jobs or 0,
                    active_jobs=row.active_jobs or 0,
                    total_applications=row.total_applications or 0,
                    hired_count=row.hired_count or 0,
                )
                for row in dept_rows
            ]

            # 8. Source breakdown
            total_source_candidates = sum(row.source_count for row in source_rows) or 1
            source_breakdown = [
                SourceRecruitmentMetric(
                    source=row.source or "Direct",
                    candidate_count=row.source_count,
                    percentage=round((row.source_count / total_source_candidates) * 100, 2),
                )
                for row in source_rows
            ]

            return RecruitmentAnalyticsResponse(
                jobs=jobs_metrics,
                applicants=applicants_metrics,
                pipeline=pipeline,
                conversion_rates=conversion_rates,
                funnel=funnel,
                department_breakdown=department_breakdown,
                source_breakdown=source_breakdown,
            )
        except SQLAlchemyError as exc:
            logger.exception("get_recruitment_analytics: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Candidate Interview Invitation & Session Management
    # ------------------------------------------------------------------

    async def validate_interview_invitation(self, token: str) -> InterviewJoinResponse:
        """Validate interview invitation token and return join details."""
        invitation = await self.repo.get_interview_invitation_by_token(token)
        if not invitation:
            raise AppException(message="Invalid invitation token.", status_code=status.HTTP_404_NOT_FOUND)
        
        if invitation.status == "EXPIRED" or invitation.expires_at < datetime.now(timezone.utc):
            invitation.status = "EXPIRED"
            await self.session.commit()
            raise AppException(message="Invitation has expired.", status_code=status.HTTP_410_GONE)
        
        if invitation.status in ("COMPLETED", "CANCELLED"):
            raise AppException(message=f"Invitation is {invitation.status.lower()}.", status_code=status.HTTP_409_CONFLICT)
        
        # Get interview and round details
        interview = await self.repo.get_interview_by_id(invitation.interview_id)
        if not interview:
            raise AppException(message="Interview not found.", status_code=status.HTTP_404_NOT_FOUND)
        
        round_obj = await self.repo.get_interview_round_by_id(invitation.round_id) if invitation.round_id else None
        if not round_obj:
            raise AppException(message="Interview round not found.", status_code=status.HTTP_404_NOT_FOUND)
        
        application = await self.repo.get_application_by_id(interview.application_id)
        job = application.job if application else None
        candidate = await self.repo.get_candidate_by_id(invitation.candidate_id)
        
        # Check if device check and consent are required
        schedule = await self.repo.get_interview_schedule_for_round(round_obj.id)
        
        return InterviewJoinResponse(
            interview_id=interview.id,
            round_id=round_obj.id,
            round_name=round_obj.round_name,
            round_order=round_obj.round_order,
            job_title=job.title if job else "Unknown Position",
            company_name=job.company.name if job and job.company else "Unknown Company",
            candidate_name=f"{candidate.first_name} {candidate.last_name}" if candidate else "Candidate",
            scheduled_date=schedule.interview_date if schedule else date.today(),
            scheduled_time=schedule.interview_time.strftime("%H:%M:%S") if schedule and schedule.interview_time else "10:00:00",
            mode=schedule.mode if schedule else "ONLINE",
            meeting_url=schedule.meeting_url if schedule else None,
            expires_at=invitation.expires_at,
            requires_device_check=not invitation.device_check_completed,
            requires_consent=not invitation.consent_given,
            grace_period_ends_at=invitation.grace_period_ends_at,
        )

    async def complete_interview_device_check(
        self,
        token: str,
        has_camera: bool,
        has_microphone: bool,
        camera_test_passed: bool,
        microphone_test_passed: bool,
        browser_info: str,
    ) -> dict:
        """Record candidate device check results."""
        invitation = await self.repo.get_interview_invitation_by_token(token)
        if not invitation:
            raise AppException(message="Invalid invitation token.", status_code=status.HTTP_404_NOT_FOUND)
        
        if not has_camera or not has_microphone or not camera_test_passed or not microphone_test_passed:
            raise AppException(message="Camera and microphone are required for the interview.", status_code=status.HTTP_400_BAD_REQUEST)
        
        invitation.device_check_completed = True
        await self.session.commit()
        
        return {"device_check_completed": True, "message": "Device check passed. You may proceed."}

    async def record_interview_consent(self, token: str, consent_given: bool) -> dict:
        """Record candidate consent for interview recording."""
        invitation = await self.repo.get_interview_invitation_by_token(token)
        if not invitation:
            raise AppException(message="Invalid invitation token.", status_code=status.HTTP_404_NOT_FOUND)
        
        if not consent_given:
            raise AppException(message="Consent is required to proceed with the interview.", status_code=status.HTTP_400_BAD_REQUEST)
        
        invitation.consent_given = True
        invitation.consent_at = datetime.now(timezone.utc)
        await self.session.commit()
        
        return {"consent_given": True, "message": "Consent recorded. You may now start the interview."}

    async def start_candidate_interview_session(self, token: str) -> dict:
        """Start the candidate interview session and return first question."""
        invitation = await self.repo.get_interview_invitation_by_token(token)
        if not invitation:
            raise AppException(message="Invalid invitation token.", status_code=status.HTTP_404_NOT_FOUND)
        
        if not invitation.device_check_completed:
            raise AppException(message="Device check must be completed first.", status_code=status.HTTP_400_BAD_REQUEST)
        
        if not invitation.consent_given:
            raise AppException(message="Consent must be given first.", status_code=status.HTTP_400_BAD_REQUEST)
        
        if invitation.status == "STARTED":
            raise AppException(message="Interview session already started.", status_code=status.HTTP_409_CONFLICT)
        
        if invitation.status == "COMPLETED":
            raise AppException(message="Interview already completed.", status_code=status.HTTP_409_CONFLICT)
        
        # Create AI Interview Session
        from app.services.ai_interview_service import AIInterviewService
        ai_service = AIInterviewService(self.session)
        
        session = await ai_service.initialize_session(
            candidate_id=invitation.candidate_id,
            job_id=invitation.interview.job_id if invitation.interview else None,
            interview_type="VIDEO",
            company_id=invitation.company_id,
            round_id=invitation.round_id,
        )
        
        # Link AI session to invitation
        invitation.status = "STARTED"
        invitation.started_at = datetime.now(timezone.utc)
        invitation.grace_period_ends_at = datetime.now(timezone.utc) + timedelta(minutes=30)
        
        # Start the session to get first question
        question = await ai_service.start_session(session.id)
        
        await self.session.commit()
        
        return {
            "ai_session_id": str(session.id),
            "invitation_id": str(invitation.id),
            "first_question": {
                "id": str(question.id),
                "text": question.question_text,
                "type": question.question_type,
                "difficulty": question.difficulty,
            } if question else None,
            "message": "Interview started. Good luck!",
        }

    # ------------------------------------------------------------------
    # Import/Export candidates/jobs
    # ------------------------------------------------------------------

    async def import_candidates_csv(self, file_content: str) -> int:
        from decimal import Decimal
        import csv
        import io
        count = 0
        try:
            f = io.StringIO(file_content)
            reader = csv.DictReader(f)
            for row in reader:
                await self.repo.create_candidate(
                    first_name=row.get("first_name", "First"),
                    last_name=row.get("last_name", "Last"),
                    email=row.get("email", ""),
                    phone=row.get("phone", ""),
                    location=row.get("location", ""),
                    skills=row.get("skills", "").split(","),
                    tags=row.get("tags", "").split(","),
                    years_experience=Decimal(row.get("years_experience", "0.0")),
                    source=row.get("source", "DIRECT"),
                    is_talent_pool=True,
                )
                count += 1
            await self.session.commit()
            return count
        except Exception as exc:
            await self.session.rollback()
            logger.error("import_candidates_csv failed: %s", exc)
            raise AppException(message="Failed to parse CSV file content.", status_code=status.HTTP_400_BAD_REQUEST)

    async def export_candidates_csv(self) -> str:
        import csv
        import io
        cands = await self.repo.list_candidates(limit=1000)
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["ID", "First Name", "Last Name", "Email", "Phone", "Location", "Experience", "Source"])
        for c in cands:
            writer.writerow([str(c.id), c.first_name, c.last_name, c.email, c.phone, c.location, str(c.years_experience), c.source])
        return output.getvalue()

    async def bulk_move_applications(
        self,
        application_ids: list[uuid.UUID],
        new_status: str,
        company_id: uuid.UUID | None = None,
    ) -> None:
        try:
            stage_upper = new_status.upper()
            for app_uuid in application_ids:
                app = await self.repo.get_application_by_id(app_uuid)
                if not app:
                    continue
                if company_id is not None:
                    app_company = app.company_id or (app.job.company_id if app.job else None)
                    if app_company != company_id:
                        raise AppException(message="Application not found.", status_code=status.HTTP_404_NOT_FOUND)
                await self.repo.update_application_status(app_uuid, stage_upper)
                await self._sync_referrals_for_application(app, stage_upper)
            await self.session.commit()
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("bulk_move_applications: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def bulk_tag_candidates(self, candidate_ids: list[uuid.UUID], tags: list[str]) -> None:
        try:
            for cid in candidate_ids:
                cand = await self.repo.get_candidate_by_id(cid)
                if cand:
                    existing = cand.tags or []
                    updated = list(set(existing + tags))
                    await self.repo.update_candidate(cid, tags=updated)
            await self.session.commit()
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("bulk_tag_candidates: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_job_publish_channels(
        self,
        job_uuid: uuid.UUID,
        company_id: uuid.UUID | None = None,
    ) -> list[JobPublishResponse]:
        from sqlalchemy import select
        from app.schemas.recruitment import JobPublishResponse

        job = await self.repo.get_job_by_id(job_uuid, company_id=company_id)
        if not job:
            raise AppException(message="Job not found.", status_code=status.HTTP_404_NOT_FOUND)

        stmt = select(JobPublishChannel).where(JobPublishChannel.job_id == job_uuid)
        res = await self.session.execute(stmt)
        db_channels = res.scalars().all()

        channel_map = {c.channel_name: c for c in db_channels}
        supported = ["career_site", "public_link", "internal_portal"]
        results = []

        frontend_base = resolve_public_frontend_base()
        
        for name in supported:
            chan = channel_map.get(name)
            if not chan:
                ukey = uuid.uuid4().hex[:10]
                chan = JobPublishChannel(
                    job_id=job_uuid,
                    channel_name=name,
                    is_active=False,
                    unique_key=ukey,
                )
                self.session.add(chan)
                await self.session.flush()
                await self.session.refresh(chan)

            url = None
            if chan.is_active:
                if name == "career_site":
                    url = f"{frontend_base}/jobs/apply/{job.slug}"
                elif name == "public_link":
                    url = f"{frontend_base}/jobs/apply/{chan.unique_key}"
                elif name == "internal_portal":
                    url = f"{frontend_base}/dashboard/employee/referrals"

            results.append(JobPublishResponse(
                channel_name=chan.channel_name,
                is_active=chan.is_active,
                published_at=chan.published_at,
                updated_at=chan.updated_at,
                unique_key=chan.unique_key,
                url=url
            ))
        
        await self.session.commit()
        return results

    async def publish_job_channel(
        self,
        job_uuid: uuid.UUID,
        channel_name: str,
        is_active: bool,
        company_id: uuid.UUID | None = None,
    ) -> JobPublishResponse:
        from sqlalchemy import select, and_
        from app.schemas.recruitment import JobPublishResponse
        
        job = await self.repo.get_job_by_id(job_uuid, company_id=company_id)
        if not job:
            raise AppException(message="Job not found.", status_code=status.HTTP_404_NOT_FOUND)

        stmt = select(JobPublishChannel).where(
            and_(JobPublishChannel.job_id == job_uuid, JobPublishChannel.channel_name == channel_name)
        )
        res = await self.session.execute(stmt)
        chan = res.scalar_one_or_none()

        if not chan:
            ukey = uuid.uuid4().hex[:10]
            chan = JobPublishChannel(
                job_id=job_uuid,
                channel_name=channel_name,
                is_active=is_active,
                unique_key=ukey,
                published_at=datetime.now(timezone.utc) if is_active else None
            )
            self.session.add(chan)
        else:
            chan.is_active = is_active
            if not chan.unique_key:
                chan.unique_key = uuid.uuid4().hex[:10]
            if is_active and not chan.published_at:
                chan.published_at = datetime.now(timezone.utc)
            elif not is_active:
                chan.published_at = None
        
        await self.session.flush()
        await self.session.refresh(chan)
        
        frontend_base = resolve_public_frontend_base()
        url = None
        if chan.is_active:
            if channel_name == "career_site":
                url = f"{frontend_base}/jobs/apply/{job.slug}"
            elif channel_name == "public_link":
                url = f"{frontend_base}/jobs/apply/{chan.unique_key}"
            elif channel_name == "internal_portal":
                url = f"{frontend_base}/dashboard/employee/referrals"

        resp = JobPublishResponse(
            channel_name=chan.channel_name,
            is_active=chan.is_active,
            published_at=chan.published_at,
            updated_at=chan.updated_at,
            unique_key=chan.unique_key,
            url=url
        )
        await self.session.commit()
        return resp

    async def get_or_create_sourcing_link(
        self,
        job_uuid: uuid.UUID,
        company_id: uuid.UUID | None = None,
    ) -> tuple[str, str]:
        from sqlalchemy import select, and_

        job = await self.repo.get_job_by_id(job_uuid, company_id=company_id)
        if not job:
            raise AppException(message="Job not found.", status_code=status.HTTP_404_NOT_FOUND)

        stmt = select(JobPublishChannel).where(
            and_(JobPublishChannel.job_id == job_uuid, JobPublishChannel.channel_name == "public_link")
        )
        res = await self.session.execute(stmt)
        chan = res.scalar_one_or_none()

        frontend_base = resolve_public_frontend_base()
        if not chan:
            ukey = uuid.uuid4().hex[:10]
            chan = JobPublishChannel(
                job_id=job_uuid,
                channel_name="public_link",
                is_active=True,
                unique_key=ukey,
                published_at=datetime.now(timezone.utc)
            )
            self.session.add(chan)
            await self.session.commit()
            return f"{frontend_base}/jobs/apply/{ukey}", ukey
        else:
            if not chan.unique_key:
                chan.unique_key = uuid.uuid4().hex[:10]
            ukey = chan.unique_key
            if not chan.is_active and job.status == "PUBLISHED":
                chan.is_active = True
                chan.published_at = datetime.now(timezone.utc)
            await self.session.commit()
            return f"{frontend_base}/jobs/apply/{ukey}", ukey

    async def close_job_position(self, job_uuid: uuid.UUID, company_id: uuid.UUID | None = None) -> None:
        from sqlalchemy import update
        
        job = await self.repo.get_job_by_id(job_uuid, company_id=company_id)
        if not job:
            raise AppException(message="Job not found.", status_code=status.HTTP_404_NOT_FOUND)

        job.status = "CLOSED"
        
        stmt = update(JobPublishChannel).where(JobPublishChannel.job_id == job_uuid).values(
            is_active=False,
            published_at=None
        )
        await self.session.execute(stmt)
        await self.session.commit()

    async def duplicate_job_custom(
        self,
        user_id: uuid.UUID,
        job_uuid: uuid.UUID,
        custom_data: JobDuplicateRequest,
        company_id: uuid.UUID | None = None,
    ) -> JobResponse:
        job = await self.repo.get_job_by_id(job_uuid, company_id=company_id)
        if not job:
            raise AppException(message="Job posting not found.", status_code=status.HTTP_404_NOT_FOUND)

        title = custom_data.title if custom_data.title else job.title + " (Copy)"
        location = custom_data.location if custom_data.location else job.location
        vacancies = custom_data.vacancies if custom_data.vacancies is not None else job.vacancies
        min_salary = custom_data.min_salary if custom_data.min_salary is not None else job.min_salary
        max_salary = custom_data.max_salary if custom_data.max_salary is not None else job.max_salary

        slug = await generate_job_slug(title, self.repo)
        new_job = await self.repo.create_job(
            company_id=job.company_id,
            title=title,
            slug=slug,
            category=job.category,
            department=job.department,
            designation=job.designation,
            employment_type=job.employment_type,
            work_mode=job.work_mode,
            currency=job.currency,
            experience_level=job.experience_level,
            experience_required=job.experience_required,
            min_experience=job.min_experience,
            max_experience=job.max_experience,
            min_salary=min_salary,
            max_salary=max_salary,
            salary_visible=job.salary_visible,
            location=location,
            vacancies=vacancies,
            job_description=job.job_description,
            responsibilities=job.responsibilities,
            requirements=job.requirements,
            benefits=job.benefits,
            application_deadline=job.application_deadline,
            interview_process_description=job.interview_process_description,
            referral_enabled=job.referral_enabled,
            referral_bonus_amount=job.referral_bonus_amount,
            referral_deadline=job.referral_deadline,
            referral_eligibility=job.referral_eligibility,
            referral_instructions=job.referral_instructions,
            application_form_config=job.application_form_config,
            status="DRAFT",
            created_by=user_id,
        )
        for skill in job.skills:
            await self.repo.add_job_skill(new_job.id, skill.skill_name)
        await self.session.commit()
        full_job = await self.repo.get_job_by_id(new_job.id)
        return await self._serialize_job_response(full_job)

    # ------------------------------------------------------------------
    # ATS Pipeline Integration
    # ------------------------------------------------------------------

    async def get_ats_pipeline_candidates(
        self,
        search: str | None = None,
        stage: str | None = None,
        status_filter: str | None = None,
        department: str | None = None,
        page: int = 1,
        limit: int = 20,
        company_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Fetch paginated list of ATS candidate pipeline records."""
        from app.repositories.ai_recruitment_repository import AIRecruitmentRepository
        ai_repo = AIRecruitmentRepository(self.session)
        offset = (page - 1) * limit
        candidates, total = await ai_repo.list_candidates(
            search=search,
            status_filter=status_filter,
            limit=limit,
            offset=offset,
            company_id=company_id,
        )

        items = []
        for c in candidates:
            raw_status = (c.get("status") or "APPLIED").upper()
            cand_stage = "Applied"
            if raw_status in {"UNDER_REVIEW", "SCREENING"}:
                cand_stage = "Screening"
            elif raw_status in {"SHORTLISTED", "ASSESSMENT"}:
                cand_stage = "Shortlisted"
            elif raw_status in {"INTERVIEW_SCHEDULED", "INTERVIEW"}:
                cand_stage = "Interview"
            elif raw_status in {"INTERVIEW_COMPLETED", "TECHNICAL"}:
                cand_stage = "Technical"
            elif raw_status in {"SELECTED", "HR"}:
                cand_stage = "HR"
            elif raw_status in {"OFFER_SENT", "OFFER"}:
                cand_stage = "Offer"
            elif raw_status in {"OFFER_ACCEPTED", "EMPLOYEE_CREATED", "HIRED"}:
                cand_stage = "Hired"

            if stage and cand_stage.lower() != stage.lower():
                continue
            if department and c.get("department") and department.lower() not in c["department"].lower():
                continue

            c["stage"] = cand_stage
            items.append(c)

        return {
            "items": items,
            "total": len(items) if (stage or department) else total,
            "page": page,
            "limit": limit,
        }

    async def get_ats_pipeline_board(
        self,
        search: str | None = None,
        department: str | None = None,
        company_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Fetch ATS hiring pipeline board grouped by hiring stages."""
        from app.repositories.ai_recruitment_repository import AIRecruitmentRepository
        ai_repo = AIRecruitmentRepository(self.session)
        candidates, total = await ai_repo.list_candidates(
            search=search,
            limit=500,
            offset=0,
            company_id=company_id,
        )

        stages_map = {
            "Applied": [],
            "Screening": [],
            "Shortlisted": [],
            "Interview": [],
            "Technical": [],
            "HR": [],
            "Offer": [],
            "Hired": [],
        }

        for c in candidates:
            raw_status = (c.get("status") or "APPLIED").upper()
            cand_stage = "Applied"
            if raw_status in {"UNDER_REVIEW", "SCREENING"}:
                cand_stage = "Screening"
            elif raw_status in {"SHORTLISTED", "ASSESSMENT"}:
                cand_stage = "Shortlisted"
            elif raw_status in {"INTERVIEW_SCHEDULED", "INTERVIEW"}:
                cand_stage = "Interview"
            elif raw_status in {"INTERVIEW_COMPLETED", "TECHNICAL"}:
                cand_stage = "Technical"
            elif raw_status in {"SELECTED", "HR"}:
                cand_stage = "HR"
            elif raw_status in {"OFFER_SENT", "OFFER"}:
                cand_stage = "Offer"
            elif raw_status in {"OFFER_ACCEPTED", "EMPLOYEE_CREATED", "HIRED"}:
                cand_stage = "Hired"

            c["stage"] = cand_stage
            if cand_stage in stages_map:
                stages_map[cand_stage].append(c)
            else:
                stages_map["Applied"].append(c)

        board = [
            {"stage": stg_name, "count": len(stg_items), "candidates": stg_items}
            for stg_name, stg_items in stages_map.items()
        ]

        return {
            "stages": board,
            "total_candidates": total,
        }


async def get_recruitment_service(
    session: AsyncSession = Depends(get_db_session),
    email_service: EmailService = Depends(get_email_service),
) -> RecruitmentService:
    return RecruitmentService(
        session=session,
        repo=RecruitmentRepository(session),
        auth_repo=AuthRepository(session),
        employee_repo=EmployeeRepository(session),
        email_service=email_service,
    )


class HttpJobBoardAdapter:
    """HTTP boundary for job-board providers; no provider credentials enter logs."""

    provider = "GENERIC"

    async def sync_job(self, integration, job) -> dict[str, Any]:
        import httpx
        if not integration.api_base_url.lower().startswith("https://"):
            raise ValueError("Job-board API must use HTTPS.")
        payload = {
            "reference": str(job.id), "title": job.title, "description": job.job_description,
            "department": job.department, "designation": job.designation, "location": job.location,
            "employment_type": job.employment_type, "vacancies": job.vacancies,
            "application_deadline": job.application_deadline.isoformat() if job.application_deadline else None,
        }
        headers = {"Authorization": f"Bearer {integration.api_token}"} if integration.api_token else {}
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
            response = await client.post(f"{integration.api_base_url.rstrip('/')}/jobs", json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Job-board provider returned an invalid response.")
        return data


class NaukriJobBoardAdapter(HttpJobBoardAdapter):
    provider = "NAUKRI"


class LinkedInJobBoardAdapter(HttpJobBoardAdapter):
    provider = "LINKEDIN"


class RecruitmentIntegrationService:
    """Tenant-scoped job-board synchronization and signed candidate ingestion."""

    def __init__(self, session: AsyncSession, adapters: dict[str, Any] | None = None) -> None:
        self.session = session
        self.adapters = adapters or {
            "NAUKRI": NaukriJobBoardAdapter(), "LINKEDIN": LinkedInJobBoardAdapter(),
        }

    async def _integration(self, company_id: uuid.UUID, provider: str):
        from app.models.recruitment import JobBoardIntegration
        integration = (await self.session.execute(select(JobBoardIntegration).where(
            JobBoardIntegration.company_id == company_id,
            JobBoardIntegration.provider == provider.upper(), JobBoardIntegration.is_active.is_(True),
        ))).scalar_one_or_none()
        if integration is None:
            raise LookupError("Job-board integration not found or inactive.")
        return integration

    async def configure_integration(
        self, *, company_id: uuid.UUID, provider: str, api_base_url: str,
        webhook_secret: str, api_token: str | None = None,
    ):
        from app.models.recruitment import JobBoardIntegration
        provider = provider.upper()
        if provider not in {"NAUKRI", "LINKEDIN"}:
            raise ValueError("Provider must be NAUKRI or LINKEDIN.")
        if len(webhook_secret) < 16:
            raise ValueError("Webhook secret must contain at least 16 characters.")
        integration = (await self.session.execute(select(JobBoardIntegration).where(
            JobBoardIntegration.company_id == company_id, JobBoardIntegration.provider == provider,
        ))).scalar_one_or_none()
        integration = integration or JobBoardIntegration(id=uuid.uuid4(), company_id=company_id, provider=provider)
        integration.api_base_url = api_base_url.strip()
        integration.api_token = api_token
        integration.webhook_secret = webhook_secret
        integration.is_active = True
        self.session.add(integration)
        await self.session.commit()
        return integration

    async def sync_job(self, job_id: uuid.UUID, *, company_id: uuid.UUID, provider: str):
        from app.models.recruitment import Job, JobBoardSync
        provider = provider.upper()
        integration = await self._integration(company_id, provider)
        job = (await self.session.execute(select(Job).where(
            Job.id == job_id, Job.company_id == company_id, Job.is_deleted.is_(False),
        ))).scalar_one_or_none()
        if job is None:
            raise LookupError("Job not found in this tenant.")
        if job.status != "PUBLISHED":
            raise ValueError("Only published jobs can be synchronized.")
        sync = (await self.session.execute(select(JobBoardSync).where(
            JobBoardSync.company_id == company_id, JobBoardSync.job_id == job_id,
            JobBoardSync.provider == provider,
        ))).scalar_one_or_none()
        sync = sync or JobBoardSync(id=uuid.uuid4(), company_id=company_id, job_id=job_id, provider=provider)
        sync.status = "SYNCING"
        sync.request_json = {"job_id": str(job.id), "title": job.title, "location": job.location}
        self.session.add(sync)
        await self.session.flush()
        try:
            response = await self.adapters[provider].sync_job(integration, job)
            external_id = response.get("id") or response.get("external_job_id") or response.get("job_id")
            if not external_id:
                raise ValueError("Job-board response did not include an external job ID.")
            sync.external_job_id = str(external_id)
            sync.response_json = response
            sync.status = "SYNCED"
            sync.last_synced_at = datetime.now(timezone.utc)
            sync.error_message = None
        except Exception as exc:
            sync.status = "FAILED"
            sync.error_message = str(exc)[:1000]
            await self.session.commit()
            raise
        await self.session.commit()
        return sync

    async def ingest_candidate_webhook(
        self, *, company_id: uuid.UUID, provider: str, raw_body: bytes, signature: str | None,
    ) -> dict[str, Any]:
        import hashlib
        import hmac
        import json
        from decimal import Decimal
        from app.models.recruitment import Application, CandidateSource, Job
        provider = provider.upper()
        integration = await self._integration(company_id, provider)
        expected = "sha256=" + hmac.new(integration.webhook_secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if not signature or not hmac.compare_digest(expected, signature):
            raise PermissionError("Invalid recruitment webhook signature.")
        try:
            payload = json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("Invalid candidate webhook JSON.") from exc
        if not isinstance(payload, dict):
            raise ValueError("Candidate webhook must contain an object.")
        external_candidate_id = str(payload.get("candidate_id") or payload.get("id") or "").strip()
        job_id = uuid.UUID(str(payload.get("job_id")))
        if not external_candidate_id:
            raise ValueError("External candidate_id is required.")
        existing = (await self.session.execute(select(CandidateSource).where(
            CandidateSource.company_id == company_id, CandidateSource.provider == provider,
            CandidateSource.external_candidate_id == external_candidate_id,
        ))).scalar_one_or_none()
        if existing:
            if existing.raw_payload != payload:
                raise ValueError("External candidate was already ingested with a different payload.")
            return {"duplicate": True, "application_id": str(existing.application_id), "source_id": str(existing.id)}
        job = (await self.session.execute(select(Job).where(
            Job.id == job_id, Job.company_id == company_id, Job.status == "PUBLISHED", Job.is_deleted.is_(False),
        ))).scalar_one_or_none()
        if job is None:
            raise LookupError("Published job not found in this tenant.")
        email = str(payload.get("email") or "").strip().lower()
        if "@" not in email:
            raise ValueError("A valid candidate email is required.")
        status_value = str(payload.get("status") or "APPLIED").upper()
        if status_value not in {"APPLIED", "SCREENING", "SHORTLISTED", "INTERVIEW", "OFFER", "HIRED", "REJECTED"}:
            raise ValueError("Unsupported candidate application status.")
        application = Application(
            id=uuid.uuid4(), company_id=company_id, job_id=job.id, candidate_id=None,
            first_name=str(payload.get("first_name") or "Candidate").strip(),
            last_name=str(payload.get("last_name") or external_candidate_id).strip(), email=email,
            phone=str(payload.get("phone") or "0000000000")[:20],
            country=str(payload.get("country") or "UNKNOWN"), state=str(payload.get("state") or "UNKNOWN"),
            city=str(payload.get("city") or "UNKNOWN"), current_company=payload.get("current_company"),
            current_designation=payload.get("current_designation"), linkedin_url=payload.get("linkedin_url"),
            experience_years=Decimal(str(payload.get("experience_years") or 0)), status=status_value,
            declaration_checked=False,
        )
        self.session.add(application)
        await self.session.flush()
        utm = payload.get("utm") if isinstance(payload.get("utm"), dict) else payload
        source = CandidateSource(
            id=uuid.uuid4(), company_id=company_id, application_id=application.id,
            provider=provider, external_candidate_id=external_candidate_id,
            utm_source=utm.get("utm_source") or provider.lower(), utm_medium=utm.get("utm_medium"),
            utm_campaign=utm.get("utm_campaign"), utm_term=utm.get("utm_term"),
            utm_content=utm.get("utm_content"), referrer=payload.get("referrer"),
            raw_payload=payload, ingested_at=datetime.now(timezone.utc),
        )
        self.session.add(source)
        await self.session.commit()
        return {"duplicate": False, "application_id": str(application.id), "source_id": str(source.id)}

    async def source_analytics(self, *, company_id: uuid.UUID) -> dict[str, Any]:
        from app.models.recruitment import Application, CandidateSource
        rows = (await self.session.execute(
            select(
                CandidateSource.provider, CandidateSource.utm_source, CandidateSource.utm_medium,
                CandidateSource.utm_campaign, Application.status, func.count(CandidateSource.id),
            ).join(Application, Application.id == CandidateSource.application_id)
            .where(CandidateSource.company_id == company_id, Application.company_id == company_id)
            .group_by(
                CandidateSource.provider, CandidateSource.utm_source, CandidateSource.utm_medium,
                CandidateSource.utm_campaign, Application.status,
            )
        )).all()
        items = [{
            "provider": provider, "utm_source": source, "utm_medium": medium,
            "utm_campaign": campaign, "application_status": status_value, "candidate_count": count,
        } for provider, source, medium, campaign, status_value, count in rows]
        return {"total_candidates": sum(item["candidate_count"] for item in items), "sources": items}
