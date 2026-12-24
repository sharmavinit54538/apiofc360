"""Recruitment repository layer: direct database operations for the Recruitment module."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, date, timezone
from typing import Any

from sqlalchemy import and_, func, or_, select, update, Date
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.recruitment import (
    Job,
    JobSkill,
    Application,
    ApplicationDocument,
    Interview,
    InterviewRound,
    InterviewSchedule,
    InterviewInvitation,
    Offer,
    OfferDocument,
    CareerPageSetting,
    Candidate,
    JobRequisition,
    JobRequisitionApprovalHistory,
    RecruitmentVendor,
    ScorecardTemplate,
    ScorecardSubmission,
    CandidateReferral,
    RecruitmentAutomationRule,
    CandidateCrmNote,
    RecruitmentNotification,
)

logger = logging.getLogger(__name__)


class RecruitmentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def _active_job_filter(self):
        return Job.is_deleted == False  # noqa: E712

    # ------------------------------------------------------------------
    # Job CRUD
    # ------------------------------------------------------------------

    async def create_job(self, **kwargs: Any) -> Job:
        job = Job(**kwargs)
        self.session.add(job)
        await self.session.flush()
        return job

    async def get_job_by_id(self, job_uuid: uuid.UUID, company_id: uuid.UUID | None = None) -> Job | None:
        conditions = [Job.id == job_uuid, self._active_job_filter()]
        if company_id is not None:
            conditions.append(Job.company_id == company_id)
        result = await self.session.execute(
            select(Job)
            .where(and_(*conditions))
            .options(selectinload(Job.skills), selectinload(Job.hiring_manager))
        )
        return result.scalar_one_or_none()

    async def get_job_by_idempotency_key(self, company_id: uuid.UUID, idempotency_key: str) -> Job | None:
        result = await self.session.execute(
            select(Job)
            .where(
                and_(
                    Job.company_id == company_id,
                    Job.idempotency_key == idempotency_key,
                    self._active_job_filter(),
                )
            )
            .options(selectinload(Job.skills), selectinload(Job.hiring_manager))
        )
        return result.scalar_one_or_none()

    async def get_job_by_slug(self, slug: str) -> Job | None:
        try:
            job_uuid = uuid.UUID(slug)
            result = await self.session.execute(
                select(Job)
                .where(and_(Job.id == job_uuid, self._active_job_filter(), Job.status == "PUBLISHED"))
                .options(selectinload(Job.skills))
            )
            job = result.scalar_one_or_none()
            if job:
                return job
        except (ValueError, AttributeError):
            pass

        result = await self.session.execute(
            select(Job)
            .where(and_(Job.slug == slug.lower(), self._active_job_filter(), Job.status == "PUBLISHED"))
            .options(selectinload(Job.skills))
        )
        return result.scalar_one_or_none()

    async def get_job_by_slug_raw(self, slug: str) -> Job | None:
        result = await self.session.execute(
            select(Job)
            .where(Job.slug == slug.lower())
            .options(selectinload(Job.skills))
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def list_jobs(
        self,
        status: str | None = None,
        search: str | None = None,
        department: str | None = None,
        location: str | None = None,
        category: str | None = None,
        company_id: uuid.UUID | None = None,
        exclude_expired: bool = False,
        referral_only: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> list[Job]:
        stmt = select(Job).where(self._active_job_filter()).options(selectinload(Job.skills))

        if company_id is not None:
            stmt = stmt.where(Job.company_id == company_id)
        if status:
            stmt = stmt.where(Job.status == status.upper())
        if department:
            stmt = stmt.where(Job.department.ilike(f"%{department}%"))
        if category:
            stmt = stmt.where(Job.category.ilike(f"%{category}%"))
        if location:
            stmt = stmt.where(Job.location.ilike(f"%{location}%"))
        if exclude_expired:
            today = date.today()
            stmt = stmt.where(or_(Job.application_deadline.is_(None), Job.application_deadline >= today))
        if referral_only:
            today = date.today()
            stmt = stmt.where(
                and_(
                    Job.referral_enabled == True,  # noqa: E712
                    or_(Job.referral_deadline.is_(None), Job.referral_deadline >= today),
                )
            )
        if search:
            pattern = f"%{search}%"
            stmt = stmt.where(
                or_(
                    Job.title.ilike(pattern),
                    Job.department.ilike(pattern),
                    Job.category.ilike(pattern),
                )
            )

        stmt = stmt.order_by(Job.created_at.desc()).limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count_jobs(
        self,
        status: str | None = None,
        search: str | None = None,
        department: str | None = None,
        location: str | None = None,
        category: str | None = None,
        company_id: uuid.UUID | None = None,
        exclude_expired: bool = False,
        referral_only: bool = False,
    ) -> int:
        stmt = select(func.count()).select_from(Job).where(self._active_job_filter())

        if company_id is not None:
            stmt = stmt.where(Job.company_id == company_id)
        if status:
            stmt = stmt.where(Job.status == status.upper())
        if department:
            stmt = stmt.where(Job.department.ilike(f"%{department}%"))
        if category:
            stmt = stmt.where(Job.category.ilike(f"%{category}%"))
        if location:
            stmt = stmt.where(Job.location.ilike(f"%{location}%"))
        if exclude_expired:
            today = date.today()
            stmt = stmt.where(or_(Job.application_deadline.is_(None), Job.application_deadline >= today))
        if referral_only:
            today = date.today()
            stmt = stmt.where(
                and_(
                    Job.referral_enabled == True,  # noqa: E712
                    or_(Job.referral_deadline.is_(None), Job.referral_deadline >= today),
                )
            )
        if search:
            pattern = f"%{search}%"
            stmt = stmt.where(
                or_(
                    Job.title.ilike(pattern),
                    Job.department.ilike(pattern),
                    Job.category.ilike(pattern),
                )
            )

        result = await self.session.execute(stmt)
        return result.scalar_one()

    async def update_job(self, job_uuid: uuid.UUID, **kwargs: Any) -> None:
        await self.session.execute(
            update(Job).where(Job.id == job_uuid).values(**kwargs)
        )

    async def soft_delete_job(self, job_uuid: uuid.UUID) -> None:
        await self.session.execute(
            update(Job)
            .where(Job.id == job_uuid)
            .values(is_deleted=True, deleted_at=func.now())
        )

    async def add_job_skill(self, job_uuid: uuid.UUID, skill_name: str) -> JobSkill:
        skill = JobSkill(job_id=job_uuid, skill_name=skill_name.strip())
        self.session.add(skill)
        await self.session.flush()
        return skill

    async def clear_job_skills(self, job_uuid: uuid.UUID) -> None:
        from sqlalchemy import delete
        await self.session.execute(
            delete(JobSkill).where(JobSkill.job_id == job_uuid)
        )

    # ------------------------------------------------------------------
    # Application CRUD
    # ------------------------------------------------------------------

    async def create_application(self, **kwargs: Any) -> Application:
        app = Application(**kwargs)
        self.session.add(app)
        await self.session.flush()
        return app

    async def get_application_by_id(self, app_uuid: uuid.UUID) -> Application | None:
        result = await self.session.execute(
            select(Application)
            .where(Application.id == app_uuid)
            .options(
                selectinload(Application.documents),
                selectinload(Application.job),
                selectinload(Application.candidate),
            )
        )
        return result.scalar_one_or_none()

    async def list_applications(
        self,
        job_id: uuid.UUID | None = None,
        status: str | None = None,
        search: str | None = None,
        company_id: uuid.UUID | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[Application]:
        stmt = select(Application).options(
            selectinload(Application.job),
            selectinload(Application.documents),
            selectinload(Application.candidate),
        )

        if company_id:
            stmt = stmt.where(
                or_(
                    Application.company_id == company_id,
                    Application.job.has(Job.company_id == company_id),
                )
            )

        if job_id:
            stmt = stmt.where(Application.job_id == job_id)
        if status:
            stmt = stmt.where(Application.status == status.upper())
        if search:
            pattern = f"%{search}%"
            stmt = stmt.where(
                or_(
                    Application.first_name.ilike(pattern),
                    Application.last_name.ilike(pattern),
                    Application.email.ilike(pattern),
                    Application.phone.ilike(pattern),
                )
            )

        stmt = stmt.order_by(Application.created_at.desc()).limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count_applications(
        self,
        job_id: uuid.UUID | None = None,
        status: str | None = None,
        search: str | None = None,
        company_id: uuid.UUID | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(Application)

        if company_id:
            stmt = stmt.where(
                or_(
                    Application.company_id == company_id,
                    Application.job.has(Job.company_id == company_id),
                )
            )

        if job_id:
            stmt = stmt.where(Application.job_id == job_id)
        if status:
            stmt = stmt.where(Application.status == status.upper())
        if search:
            pattern = f"%{search}%"
            stmt = stmt.where(
                or_(
                    Application.first_name.ilike(pattern),
                    Application.last_name.ilike(pattern),
                    Application.email.ilike(pattern),
                    Application.phone.ilike(pattern),
                )
            )

        result = await self.session.execute(stmt)
        return result.scalar_one()

    async def update_application_status(self, app_uuid: uuid.UUID, status: str) -> None:
        await self.session.execute(
            update(Application).where(Application.id == app_uuid).values(status=status.upper())
        )

    async def get_application_by_job_and_email(self, job_uuid: uuid.UUID, email: str) -> Application | None:
        result = await self.session.execute(
            select(Application).where(
                and_(
                    Application.job_id == job_uuid,
                    func.lower(Application.email) == email.lower().strip(),
                )
            )
        )
        return result.scalar_one_or_none()

    async def add_application_document(self, **kwargs: Any) -> ApplicationDocument:
        doc = ApplicationDocument(**kwargs)
        self.session.add(doc)
        await self.session.flush()
        return doc

    # ------------------------------------------------------------------
    # Interview Operations
    # ------------------------------------------------------------------

    async def create_interview(self, **kwargs: Any) -> Interview:
        obj = Interview(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_interview_by_id(self, int_uuid: uuid.UUID) -> Interview | None:
        result = await self.session.execute(
            select(Interview)
            .where(Interview.id == int_uuid)
            .options(
                selectinload(Interview.rounds),
                selectinload(Interview.schedules),
                selectinload(Interview.application).selectinload(Application.job),
            )
        )
        return result.scalar_one_or_none()

    async def get_interview_by_application_id(self, app_uuid: uuid.UUID) -> Interview | None:
        result = await self.session.execute(
            select(Interview)
            .where(Interview.application_id == app_uuid)
            .options(
                selectinload(Interview.rounds),
                selectinload(Interview.schedules),
                selectinload(Interview.application).selectinload(Application.job),
            )
        )
        return result.scalar_one_or_none()

    async def create_interview_round(self, **kwargs: Any) -> InterviewRound:
        obj = InterviewRound(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_interview_round_by_id(self, round_uuid: uuid.UUID) -> InterviewRound | None:
        result = await self.session.execute(
            select(InterviewRound).where(InterviewRound.id == round_uuid)
        )
        return result.scalar_one_or_none()

    async def update_interview_round(self, round_uuid: uuid.UUID, **kwargs: Any) -> None:
        await self.session.execute(
            update(InterviewRound).where(InterviewRound.id == round_uuid).values(**kwargs)
        )

    async def update_interview_status(self, int_uuid: uuid.UUID, status: str, current_round_index: int | None = None) -> None:
        vals = {"status": status.upper()}
        if current_round_index is not None:
            vals["current_round_index"] = current_round_index
        await self.session.execute(
            update(Interview).where(Interview.id == int_uuid).values(**vals)
        )

    # ------------------------------------------------------------------
    # Interview Scheduling (limited to next 7 days, double book check)
    # ------------------------------------------------------------------

    async def check_double_booking(self, check_date: date, check_time: Any) -> bool:
        """Return True if a slot is already booked for this date and time."""
        result = await self.session.execute(
            select(InterviewSchedule).where(
                and_(
                    InterviewSchedule.interview_date == check_date,
                    InterviewSchedule.interview_time == check_time,
                    InterviewSchedule.invitation_used_at.is_not(None),
                )
            )
        )
        return result.scalar_one_or_none() is not None

    async def check_double_booking_for_round(self, round_id: uuid.UUID, check_date: date, check_time: Any) -> bool:
        """Return True if a slot is already booked for this round, date and time."""
        result = await self.session.execute(
            select(InterviewSchedule).where(
                and_(
                    InterviewSchedule.round_id == round_id,
                    InterviewSchedule.interview_date == check_date,
                    InterviewSchedule.interview_time == check_time,
                    InterviewSchedule.invitation_used_at.is_not(None),
                )
            )
        )
        return result.scalar_one_or_none() is not None

    async def get_interview_schedule_by_invitation_token(self, token: str) -> InterviewSchedule | None:
        """Get interview schedule by invitation token."""
        result = await self.session.execute(
            select(InterviewSchedule).where(
                InterviewSchedule.invitation_token == token
            ).with_for_update().options(
                selectinload(InterviewSchedule.interview),
                selectinload(InterviewSchedule.round),
            )
        )
        return result.scalar_one_or_none()

    async def get_interview_schedule_for_round(self, round_id: uuid.UUID) -> InterviewSchedule | None:
        """Get interview schedule for a specific round."""
        result = await self.session.execute(
            select(InterviewSchedule).where(
                InterviewSchedule.round_id == round_id
            )
        )
        return result.scalar_one_or_none()

    # Interview Invitation methods
    async def create_interview_invitation(self, **kwargs: Any) -> InterviewInvitation:
        obj = InterviewInvitation(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_interview_invitation_by_token(self, token: str) -> InterviewInvitation | None:
        result = await self.session.execute(
            select(InterviewInvitation).where(InterviewInvitation.token == token)
        )
        return result.scalar_one_or_none()

    async def get_interview_invitations_for_interview(self, interview_id: uuid.UUID) -> list[InterviewInvitation]:
        result = await self.session.execute(
            select(InterviewInvitation).where(InterviewInvitation.interview_id == interview_id)
        )
        return list(result.scalars().all())

    async def update_interview_invitation(self, invitation_id: uuid.UUID, **kwargs: Any) -> None:
        await self.session.execute(
            update(InterviewInvitation).where(InterviewInvitation.id == invitation_id).values(**kwargs)
        )

    async def create_interview_schedule(self, **kwargs: Any) -> InterviewSchedule:
        obj = InterviewSchedule(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def list_interviews(
        self,
        status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[Interview]:
        stmt = select(Interview).options(
            selectinload(Interview.rounds),
            selectinload(Interview.schedules),
            selectinload(Interview.application).selectinload(Application.job),
        )
        if status:
            stmt = stmt.where(Interview.status == status.upper())
        stmt = stmt.order_by(Interview.created_at.desc()).limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count_interviews(self, status: str | None = None) -> int:
        stmt = select(func.count()).select_from(Interview)
        if status:
            stmt = stmt.where(Interview.status == status.upper())
        result = await self.session.execute(stmt)
        return result.scalar_one()

    # ------------------------------------------------------------------
    # Offer Management
    # ------------------------------------------------------------------

    async def create_offer(self, **kwargs: Any) -> Offer:
        obj = Offer(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_offer_by_id(self, offer_uuid: uuid.UUID) -> Offer | None:
        result = await self.session.execute(
            select(Offer)
            .where(Offer.id == offer_uuid)
            .options(
                selectinload(Offer.documents),
                selectinload(Offer.application),
            )
        )
        return result.scalar_one_or_none()

    async def get_offer_by_application_id(self, app_uuid: uuid.UUID) -> Offer | None:
        result = await self.session.execute(
            select(Offer)
            .where(Offer.application_id == app_uuid)
            .options(
                selectinload(Offer.documents),
                selectinload(Offer.application),
            )
        )
        return result.scalar_one_or_none()

    async def update_offer_status(self, offer_uuid: uuid.UUID, status: str) -> None:
        await self.session.execute(
            update(Offer).where(Offer.id == offer_uuid).values(status=status.upper())
        )

    async def create_offer_document(self, **kwargs: Any) -> OfferDocument:
        obj = OfferDocument(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    # ------------------------------------------------------------------
    # Dashboard Metrics
    # ------------------------------------------------------------------

    async def get_dashboard_metrics(self, company_id: uuid.UUID | None = None) -> dict[str, int]:
        import asyncio
        from sqlalchemy import case, cast, Date

        today = date.today()

        # 1. Job metrics (single pass)
        job_filter = [self._active_job_filter()]
        if company_id:
            job_filter.append(Job.company_id == company_id)

        stmt_jobs = select(
            func.count(Job.id).label("total_jobs"),
            func.count(case((Job.status == "PUBLISHED", 1))).label("published_jobs"),
            func.count(case((Job.status == "DRAFT", 1))).label("draft_jobs"),
            func.count(case((Job.status == "CLOSED", 1))).label("closed_jobs"),
        ).where(and_(*job_filter))

        # 2. Application metrics (single pass)
        app_filter = []
        if company_id:
            app_filter.append(
                or_(
                    Application.company_id == company_id,
                    Application.job_id.in_(select(Job.id).where(Job.company_id == company_id)),
                )
            )

        stmt_apps = select(
            func.count(Application.id).label("total_applications"),
            func.count(case((cast(Application.created_at, Date) == today, 1))).label("applications_today"),
            func.count(case((Application.status == "SHORTLISTED", 1))).label("shortlisted_applications"),
            func.count(case((Application.status == "REJECTED", 1))).label("rejected_applications"),
            func.count(case((Application.status == "EMPLOYEE_CREATED", 1))).label("employees_hired"),
        )
        if app_filter:
            stmt_apps = stmt_apps.where(and_(*app_filter))

        # 3. Interview metrics
        int_filter = [Interview.status == "SCHEDULED"]
        if company_id:
            int_filter.append(Interview.company_id == company_id)
        stmt_interviews = select(func.count(Interview.id)).where(and_(*int_filter))

        # 4. Offer metrics (single pass)
        off_filter = []
        if company_id:
            off_filter.append(Offer.company_id == company_id)
        stmt_offers = select(
            func.count(case((Offer.status == "SENT", 1))).label("offers_sent"),
            func.count(case((Offer.status == "ACCEPTED", 1))).label("offers_accepted"),
        )
        if off_filter:
            stmt_offers = stmt_offers.where(and_(*off_filter))

        # Execute queries sequentially on the single session
        job_res = await self.session.execute(stmt_jobs)
        app_res = await self.session.execute(stmt_apps)
        int_res = await self.session.execute(stmt_interviews)
        off_res = await self.session.execute(stmt_offers)

        job_row = job_res.one()
        app_row = app_res.one()
        int_val = int_res.scalar() or 0
        off_row = off_res.one()

        return {
            "total_jobs": job_row.total_jobs or 0,
            "published_jobs": job_row.published_jobs or 0,
            "draft_jobs": job_row.draft_jobs or 0,
            "closed_jobs": job_row.closed_jobs or 0,
            "total_applications": app_row.total_applications or 0,
            "applications_today": app_row.applications_today or 0,
            "shortlisted_count": app_row.shortlisted_applications or 0,
            "rejected_count": app_row.rejected_applications or 0,
            "interviews_scheduled_count": int_val,
            "offers_sent_count": off_row.offers_sent or 0,
            "offers_accepted_count": off_row.offers_accepted or 0,
            "employees_hired_count": app_row.employees_hired or 0,
        }

    # ------------------------------------------------------------------
    # Recruitment Analytics Aggregations
    # ------------------------------------------------------------------

    async def get_recruitment_analytics_data(
        self,
        company_id: uuid.UUID | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        department: str | None = None,
        location: str | None = None,
        job_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Aggregate recruitment funnel, job volume, pipeline, and department metrics efficiently."""
        from sqlalchemy import case, cast, Date
        from app.models.user import User

        today = date.today()
        first_of_month = today.replace(day=1)

        # 1. Job metrics
        job_filters = [self._active_job_filter()]
        if company_id:
            job_filters.append(Job.company_id == company_id)
        if department:
            job_filters.append(Job.department.ilike(f"%{department}%"))
        if location:
            job_filters.append(Job.location.ilike(f"%{location}%"))
        if job_id:
            job_filters.append(Job.id == job_id)
        if start_date:
            job_filters.append(cast(Job.created_at, Date) >= start_date)
        if end_date:
            job_filters.append(cast(Job.created_at, Date) <= end_date)

        stmt_jobs = select(
            func.count(Job.id).label("total_jobs"),
            func.count(case((Job.status.in_(["PUBLISHED", "ACTIVE", "OPEN"]), 1))).label("active_jobs"),
            func.count(case((Job.status == "DRAFT", 1))).label("draft_jobs"),
            func.count(case((Job.status == "CLOSED", 1))).label("closed_jobs"),
            func.coalesce(func.sum(Job.vacancies), 0).label("total_vacancies"),
        ).where(and_(*job_filters))

        # 2. Requisition metrics
        req_filters = []
        if company_id:
            req_filters.append(
                or_(
                    JobRequisition.company_id == company_id,
                    JobRequisition.requested_by.in_(
                        select(User.id).where(User.company_id == company_id)
                    ),
                )
            )
        if department:
            req_filters.append(JobRequisition.department.ilike(f"%{department}%"))
        if location:
            req_filters.append(JobRequisition.location.ilike(f"%{location}%"))
        if start_date:
            req_filters.append(cast(JobRequisition.created_at, Date) >= start_date)
        if end_date:
            req_filters.append(cast(JobRequisition.created_at, Date) <= end_date)

        stmt_reqs = select(
            func.count(JobRequisition.id).label("total_requisitions"),
            func.count(case((JobRequisition.status.in_(["APPROVED", "PARTIALLY_FILLED", "CONVERTED"]), 1))).label("active_requisitions"),
            func.count(case((JobRequisition.status.in_(["PENDING", "IN_REVIEW"]), 1))).label("pending_requisitions"),
            func.count(case((JobRequisition.status.in_(["REJECTED", "CANCELLED", "CLOSED"]), 1))).label("closed_requisitions"),
        )
        if req_filters:
            stmt_reqs = stmt_reqs.where(and_(*req_filters))

        # 3. Application metrics & filters
        app_filters = []
        if company_id:
            app_filters.append(
                or_(
                    Application.company_id == company_id,
                    Application.job_id.in_(select(Job.id).where(Job.company_id == company_id)),
                )
            )
        if job_id:
            app_filters.append(Application.job_id == job_id)
        if department or location:
            sub_job_filters = [self._active_job_filter()]
            if company_id:
                sub_job_filters.append(Job.company_id == company_id)
            if department:
                sub_job_filters.append(Job.department.ilike(f"%{department}%"))
            if location:
                sub_job_filters.append(Job.location.ilike(f"%{location}%"))
            app_filters.append(
                Application.job_id.in_(select(Job.id).where(and_(*sub_job_filters)))
            )
        if start_date:
            app_filters.append(cast(Application.created_at, Date) >= start_date)
        if end_date:
            app_filters.append(cast(Application.created_at, Date) <= end_date)

        # 3a. Application status grouping for pipeline breakdown
        stmt_app_status = select(
            Application.status,
            func.count(Application.id).label("status_count"),
        )
        if app_filters:
            stmt_app_status = stmt_app_status.where(and_(*app_filters))
        stmt_app_status = stmt_app_status.group_by(Application.status)

        # 3b. Temporal application summary
        stmt_app_summary = select(
            func.count(Application.id).label("total_applications"),
            func.count(case((cast(Application.created_at, Date) == today, 1))).label("applications_today"),
            func.count(case((cast(Application.created_at, Date) >= first_of_month, 1))).label("applications_this_month"),
            func.count(func.distinct(Application.email)).label("unique_applicants"),
        )
        if app_filters:
            stmt_app_summary = stmt_app_summary.where(and_(*app_filters))

        # 4. Candidate metrics (strictly tenant-isolated; filter by job/dept/location when specified)
        cand_filters = []
        if company_id:
            cand_filters.append(
                or_(
                    Candidate.company_id == company_id,
                    and_(
                        Candidate.company_id.is_(None),
                        or_(
                            Candidate.applications.any(Application.company_id == company_id),
                            Candidate.applications.any(
                                Application.job_id.in_(select(Job.id).where(Job.company_id == company_id))
                            ),
                        ),
                    ),
                )
            )
        if job_id or department or location:
            cand_filters.append(Candidate.applications.any(and_(*app_filters)) if app_filters else Candidate.applications.any())
        if start_date:
            cand_filters.append(cast(Candidate.created_at, Date) >= start_date)
        if end_date:
            cand_filters.append(cast(Candidate.created_at, Date) <= end_date)

        stmt_cand = select(
            func.count(Candidate.id).label("total_candidates"),
            func.count(case((Candidate.is_talent_pool == True, 1))).label("talent_pool_candidates"),  # noqa: E712
        )
        if cand_filters:
            stmt_cand = stmt_cand.where(and_(*cand_filters))

        # 5. Candidate Source distribution
        stmt_sources = select(
            Candidate.source,
            func.count(Candidate.id).label("source_count"),
        )
        if cand_filters:
            stmt_sources = stmt_sources.where(and_(*cand_filters))
        stmt_sources = stmt_sources.group_by(Candidate.source).order_by(func.count(Candidate.id).desc())

        # 6. Department breakdown
        dept_job_filters = [self._active_job_filter()]
        if company_id:
            dept_job_filters.append(Job.company_id == company_id)
        if department:
            dept_job_filters.append(Job.department.ilike(f"%{department}%"))
        if location:
            dept_job_filters.append(Job.location.ilike(f"%{location}%"))
        if job_id:
            dept_job_filters.append(Job.id == job_id)

        stmt_dept = (
            select(
                Job.department,
                func.count(func.distinct(Job.id)).label("total_jobs"),
                func.count(func.distinct(case((Job.status.in_(["PUBLISHED", "ACTIVE"]), Job.id)))).label("active_jobs"),
                func.count(Application.id).label("total_applications"),
                func.count(case((Application.status.in_(["OFFER_ACCEPTED", "EMPLOYEE_CREATED"]), 1))).label("hired_count"),
            )
            .outerjoin(Application, Application.job_id == Job.id)
            .where(and_(*dept_job_filters))
            .group_by(Job.department)
            .order_by(func.count(Application.id).desc())
            .limit(10)
        )

        # 7. Timestamps for hired candidates (time-to-hire)
        stmt_hired = select(Application.created_at, Application.updated_at).where(
            and_(
                Application.status.in_(["OFFER_ACCEPTED", "EMPLOYEE_CREATED"]),
                *app_filters,
            )
        )

        # Execute all queries sequentially on the session
        job_res = await self.session.execute(stmt_jobs)
        req_res = await self.session.execute(stmt_reqs)
        app_status_res = await self.session.execute(stmt_app_status)
        app_sum_res = await self.session.execute(stmt_app_summary)
        cand_res = await self.session.execute(stmt_cand)
        sources_res = await self.session.execute(stmt_sources)
        dept_res = await self.session.execute(stmt_dept)
        hired_res = await self.session.execute(stmt_hired)

        status_counts = {
            str(row[0]).upper(): row[1]
            for row in app_status_res.all()
            if row[0] is not None
        }

        return {
            "job_row": job_res.one(),
            "req_row": req_res.one(),
            "status_counts": status_counts,
            "app_summary_row": app_sum_res.one(),
            "cand_row": cand_res.one(),
            "source_rows": sources_res.all(),
            "dept_rows": dept_res.all(),
            "hired_rows": hired_res.all(),
        }


    # ------------------------------------------------------------------
    # Candidate CRUD
    # ------------------------------------------------------------------

    async def create_candidate(self, **kwargs: Any) -> Candidate:
        obj = Candidate(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_candidate_by_email_and_company(self, email: str, company_id: uuid.UUID) -> Candidate | None:
        result = await self.session.execute(
            select(Candidate).where(
                and_(
                    Candidate.email == email.lower().strip(),
                    Candidate.company_id == company_id,
                )
            )
        )
        return result.scalar_one_or_none()

    async def get_candidate_by_id(self, candidate_uuid: uuid.UUID) -> Candidate | None:
        result = await self.session.execute(
            select(Candidate)
            .where(Candidate.id == candidate_uuid)
            .options(
                selectinload(Candidate.applications).selectinload(Application.job),
                selectinload(Candidate.notes).selectinload(CandidateCrmNote.author),
                selectinload(Candidate.vendor),
            )
        )
        return result.scalar_one_or_none()

    async def get_candidate_by_email(self, email: str) -> Candidate | None:
        result = await self.session.execute(
            select(Candidate).where(Candidate.email == email.lower().strip())
        )
        return result.scalar_one_or_none()

    async def list_candidates(
        self,
        is_talent_pool: bool | None = None,
        search: str | None = None,
        tag: str | None = None,
        limit: int = 50,
        offset: int = 0,
        company_id: uuid.UUID | None = None,
    ) -> list[Candidate]:
        stmt = select(Candidate).options(
            selectinload(Candidate.applications).selectinload(Application.job)
        )
        if company_id:
            stmt = stmt.where(
                or_(
                    Candidate.company_id == company_id,
                    and_(
                        Candidate.company_id.is_(None),
                        or_(
                            Candidate.applications.any(Application.company_id == company_id),
                            Candidate.applications.any(
                                Application.job_id.in_(select(Job.id).where(Job.company_id == company_id))
                            ),
                        ),
                    ),
                )
            )
        if is_talent_pool is not None:
            stmt = stmt.where(Candidate.is_talent_pool == is_talent_pool)
        if tag:
            stmt = stmt.where(
                or_(
                    Candidate.tags.contains([tag]),
                    Candidate.skills.contains([tag])
                )
            )
        if search:
            pattern = f"%{search}%"
            stmt = stmt.where(
                or_(
                    Candidate.first_name.ilike(pattern),
                    Candidate.last_name.ilike(pattern),
                    Candidate.email.ilike(pattern),
                    Candidate.phone.ilike(pattern),
                    Candidate.location.ilike(pattern),
                    Candidate.applications.any(
                        Application.job_id.in_(
                            select(Job.id).where(
                                or_(
                                    Job.title.ilike(pattern),
                                    Job.department.ilike(pattern),
                                )
                            )
                        )
                    ),
                )
            )
        stmt = stmt.order_by(Candidate.created_at.desc()).limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count_candidates(
        self,
        is_talent_pool: bool | None = None,
        search: str | None = None,
        tag: str | None = None,
        company_id: uuid.UUID | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(Candidate)
        if company_id:
            stmt = stmt.where(
                or_(
                    Candidate.company_id == company_id,
                    and_(
                        Candidate.company_id.is_(None),
                        or_(
                            Candidate.applications.any(Application.company_id == company_id),
                            Candidate.applications.any(
                                Application.job_id.in_(select(Job.id).where(Job.company_id == company_id))
                            ),
                        ),
                    ),
                )
            )
        if is_talent_pool is not None:
            stmt = stmt.where(Candidate.is_talent_pool == is_talent_pool)
        if tag:
            stmt = stmt.where(
                or_(
                    Candidate.tags.contains([tag]),
                    Candidate.skills.contains([tag])
                )
            )
        if search:
            pattern = f"%{search}%"
            stmt = stmt.where(
                or_(
                    Candidate.first_name.ilike(pattern),
                    Candidate.last_name.ilike(pattern),
                    Candidate.email.ilike(pattern),
                    Candidate.location.ilike(pattern),
                )
            )
        result = await self.session.execute(stmt)
        return result.scalar_one()

    async def update_candidate(self, candidate_uuid: uuid.UUID, **kwargs: Any) -> None:
        await self.session.execute(
            update(Candidate).where(Candidate.id == candidate_uuid).values(**kwargs)
        )

    async def delete_candidate(self, candidate_uuid: uuid.UUID) -> None:
        from sqlalchemy import delete
        await self.session.execute(
            delete(Candidate).where(Candidate.id == candidate_uuid)
        )

    # ------------------------------------------------------------------
    # Job Requisitions CRUD
    # ------------------------------------------------------------------

    async def create_requisition(self, **kwargs: Any) -> JobRequisition:
        obj = JobRequisition(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_requisition_by_id(self, req_uuid: uuid.UUID, company_id: uuid.UUID | None = None) -> JobRequisition | None:
        conditions = [JobRequisition.id == req_uuid]
        if company_id is not None:
            conditions.append(JobRequisition.company_id == company_id)
        result = await self.session.execute(
            select(JobRequisition)
            .where(and_(*conditions))
            .options(
                selectinload(JobRequisition.requester),
                selectinload(JobRequisition.approver),
                selectinload(JobRequisition.canceller),
                selectinload(JobRequisition.hiring_manager),
                selectinload(JobRequisition.jobs),
                selectinload(JobRequisition.approval_history).selectinload(JobRequisitionApprovalHistory.actor),
            )
        )
        return result.scalar_one_or_none()

    async def get_requisition_by_idempotency_key(self, company_id: uuid.UUID, idempotency_key: str) -> JobRequisition | None:
        result = await self.session.execute(
            select(JobRequisition)
            .where(and_(JobRequisition.company_id == company_id, JobRequisition.idempotency_key == idempotency_key))
            .options(
                selectinload(JobRequisition.requester),
                selectinload(JobRequisition.approver),
                selectinload(JobRequisition.canceller),
                selectinload(JobRequisition.hiring_manager),
                selectinload(JobRequisition.jobs),
                selectinload(JobRequisition.approval_history).selectinload(JobRequisitionApprovalHistory.actor),
            )
        )
        return result.scalar_one_or_none()

    async def list_requisitions(
        self,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
        company_id: uuid.UUID | None = None,
    ) -> list[JobRequisition]:
        stmt = select(JobRequisition).options(
            selectinload(JobRequisition.requester),
            selectinload(JobRequisition.approver),
            selectinload(JobRequisition.canceller),
            selectinload(JobRequisition.hiring_manager),
            selectinload(JobRequisition.jobs),
            selectinload(JobRequisition.approval_history).selectinload(JobRequisitionApprovalHistory.actor),
        )
        if company_id is not None:
            stmt = stmt.where(JobRequisition.company_id == company_id)
        if status:
            stmt = stmt.where(JobRequisition.status == status.upper())
        stmt = stmt.order_by(JobRequisition.created_at.desc()).limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count_requisitions(self, status: str | None = None, company_id: uuid.UUID | None = None) -> int:
        stmt = select(func.count()).select_from(JobRequisition)
        if company_id is not None:
            stmt = stmt.where(JobRequisition.company_id == company_id)
        if status:
            stmt = stmt.where(JobRequisition.status == status.upper())
        result = await self.session.execute(stmt)
        return result.scalar_one()

    async def update_requisition_status(
        self, req_uuid: uuid.UUID, status: str, approved_by: uuid.UUID | None = None, company_id: uuid.UUID | None = None
    ) -> None:
        conditions = [JobRequisition.id == req_uuid]
        if company_id is not None:
            conditions.append(JobRequisition.company_id == company_id)
        vals: dict[str, Any] = {"status": status.upper()}
        if approved_by:
            vals["approved_by"] = approved_by
            vals["approved_at"] = func.now()
        await self.session.execute(
            update(JobRequisition).where(and_(*conditions)).values(**vals)
        )

    async def add_requisition_approval_history(self, **kwargs: Any) -> JobRequisitionApprovalHistory:
        data = dict(kwargs)
        if "metadata" in data and "meta_data" not in data:
            data["meta_data"] = data.pop("metadata")
        elif "approval_metadata" in data and "meta_data" not in data:
            data["meta_data"] = data.pop("approval_metadata")
        obj = JobRequisitionApprovalHistory(**data)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_requisition_approval_history(self, req_uuid: uuid.UUID) -> list[JobRequisitionApprovalHistory]:
        result = await self.session.execute(
            select(JobRequisitionApprovalHistory)
            .where(JobRequisitionApprovalHistory.requisition_id == req_uuid)
            .options(selectinload(JobRequisitionApprovalHistory.actor))
            .order_by(JobRequisitionApprovalHistory.created_at.desc())
        )
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Recruitment Vendors CRUD
    # ------------------------------------------------------------------

    async def create_vendor(self, **kwargs: Any) -> RecruitmentVendor:
        obj = RecruitmentVendor(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_vendor_by_id(self, vendor_uuid: uuid.UUID) -> RecruitmentVendor | None:
        result = await self.session.execute(
            select(RecruitmentVendor).where(RecruitmentVendor.id == vendor_uuid)
        )
        return result.scalar_one_or_none()

    async def list_vendors(self, limit: int = 50, offset: int = 0) -> list[RecruitmentVendor]:
        stmt = select(RecruitmentVendor).order_by(RecruitmentVendor.name.asc()).limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count_vendors(self) -> int:
        result = await self.session.execute(select(func.count()).select_from(RecruitmentVendor))
        return result.scalar_one()

    async def update_vendor(self, vendor_uuid: uuid.UUID, **kwargs: Any) -> None:
        await self.session.execute(
            update(RecruitmentVendor).where(RecruitmentVendor.id == vendor_uuid).values(**kwargs)
        )

    async def delete_vendor(self, vendor_uuid: uuid.UUID) -> None:
        from sqlalchemy import delete
        await self.session.execute(
            delete(RecruitmentVendor).where(RecruitmentVendor.id == vendor_uuid)
        )

    # ------------------------------------------------------------------
    # Scorecards CRUD
    # ------------------------------------------------------------------

    async def create_scorecard_template(self, **kwargs: Any) -> ScorecardTemplate:
        obj = ScorecardTemplate(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_scorecard_template_by_id(self, template_uuid: uuid.UUID) -> ScorecardTemplate | None:
        result = await self.session.execute(
            select(ScorecardTemplate).where(ScorecardTemplate.id == template_uuid)
        )
        return result.scalar_one_or_none()

    async def list_scorecard_templates(self, department: str | None = None) -> list[ScorecardTemplate]:
        stmt = select(ScorecardTemplate)
        if department:
            stmt = stmt.where(ScorecardTemplate.department.ilike(f"%{department}%"))
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def create_scorecard_submission(self, **kwargs: Any) -> ScorecardSubmission:
        obj = ScorecardSubmission(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_scorecard_submissions_for_round(self, round_uuid: uuid.UUID) -> list[ScorecardSubmission]:
        result = await self.session.execute(
            select(ScorecardSubmission)
            .where(ScorecardSubmission.interview_round_id == round_uuid)
            .options(selectinload(ScorecardSubmission.submitter))
        )
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Referrals CRUD
    # ------------------------------------------------------------------

    async def create_referral(self, **kwargs: Any) -> CandidateReferral:
        obj = CandidateReferral(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_referral_by_id(self, referral_uuid: uuid.UUID) -> CandidateReferral | None:
        result = await self.session.execute(
            select(CandidateReferral)
            .where(CandidateReferral.id == referral_uuid)
            .options(
                selectinload(CandidateReferral.candidate),
                selectinload(CandidateReferral.employee),
                selectinload(CandidateReferral.job),
            )
        )
        return result.scalar_one_or_none()

    async def list_referrals(
        self,
        limit: int = 50,
        offset: int = 0,
        company_id: uuid.UUID | None = None,
        employee_id: uuid.UUID | None = None,
        job_id: uuid.UUID | None = None,
    ) -> list[CandidateReferral]:
        stmt = select(CandidateReferral).options(
            selectinload(CandidateReferral.candidate),
            selectinload(CandidateReferral.employee),
            selectinload(CandidateReferral.job),
        )
        if company_id is not None:
            stmt = stmt.where(CandidateReferral.company_id == company_id)
        if employee_id is not None:
            stmt = stmt.where(CandidateReferral.employee_id == employee_id)
        if job_id is not None:
            stmt = stmt.where(CandidateReferral.job_id == job_id)
        stmt = stmt.order_by(CandidateReferral.created_at.desc()).limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count_referrals(
        self,
        company_id: uuid.UUID | None = None,
        employee_id: uuid.UUID | None = None,
        job_id: uuid.UUID | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(CandidateReferral)
        if company_id is not None:
            stmt = stmt.where(CandidateReferral.company_id == company_id)
        if employee_id is not None:
            stmt = stmt.where(CandidateReferral.employee_id == employee_id)
        if job_id is not None:
            stmt = stmt.where(CandidateReferral.job_id == job_id)
        result = await self.session.execute(stmt)
        return result.scalar_one()

    async def get_referral_by_job_and_email(self, job_uuid: uuid.UUID, email: str) -> CandidateReferral | None:
        normalized = email.lower().strip()
        result = await self.session.execute(
            select(CandidateReferral).where(
                and_(
                    CandidateReferral.job_id == job_uuid,
                    or_(
                        func.lower(CandidateReferral.candidate_email) == normalized,
                        CandidateReferral.candidate.has(func.lower(Candidate.email) == normalized),
                    ),
                )
            )
        )
        return result.scalar_one_or_none()

    async def update_referral_status(
        self,
        referral_uuid: uuid.UUID,
        status: str,
        reward_status: str | None = None,
        bonus_eligible: bool | None = None,
        company_id: uuid.UUID | None = None,
    ) -> None:
        vals: dict[str, Any] = {"status": status.upper()}
        if reward_status:
            vals["reward_status"] = reward_status.upper()
        if bonus_eligible is not None:
            vals["bonus_eligible"] = bonus_eligible
        stmt = update(CandidateReferral).where(CandidateReferral.id == referral_uuid)
        if company_id is not None:
            stmt = stmt.where(CandidateReferral.company_id == company_id)
        await self.session.execute(stmt.values(**vals))

    # ------------------------------------------------------------------
    # Automations CRUD
    # ------------------------------------------------------------------

    async def create_automation_rule(self, **kwargs: Any) -> RecruitmentAutomationRule:
        obj = RecruitmentAutomationRule(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def list_automation_rules(self, active_only: bool = False) -> list[RecruitmentAutomationRule]:
        stmt = select(RecruitmentAutomationRule)
        if active_only:
            stmt = stmt.where(RecruitmentAutomationRule.is_active == True)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def update_automation_rule(self, rule_uuid: uuid.UUID, **kwargs: Any) -> None:
        await self.session.execute(
            update(RecruitmentAutomationRule).where(RecruitmentAutomationRule.id == rule_uuid).values(**kwargs)
        )

    # ------------------------------------------------------------------
    # CRM Notes CRUD
    # ------------------------------------------------------------------

    async def create_crm_note(self, **kwargs: Any) -> CandidateCrmNote:
        obj = CandidateCrmNote(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def list_crm_notes_for_candidate(self, candidate_uuid: uuid.UUID) -> list[CandidateCrmNote]:
        result = await self.session.execute(
            select(CandidateCrmNote)
            .where(CandidateCrmNote.candidate_id == candidate_uuid)
            .options(selectinload(CandidateCrmNote.author))
            .order_by(CandidateCrmNote.created_at.desc())
        )
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Recruitment Notifications CRUD
    # ------------------------------------------------------------------

    async def create_recruitment_notification(self, **kwargs: Any) -> RecruitmentNotification:
        obj = RecruitmentNotification(**kwargs)
        self.session.add(obj)
        await self.session.flush()

        try:
            from app.models.user import User
            from app.services import notification_service
            user_id = kwargs.get("user_id")
            if user_id:
                user = await self.session.get(User, user_id)
                company_id = getattr(user, "company_id", None)
                if company_id:
                    await notification_service.notify(
                        self.session,
                        company_id=company_id,
                        recipient_ids=[user_id],
                        type=str(kwargs.get("type") or "recruitment.alert"),
                        category="recruitment",
                        module="recruitment",
                        title=str(kwargs.get("title") or "Recruitment Notification")[:200],
                        body=str(kwargs.get("message") or kwargs.get("body") or "Recruitment update")[:1000],
                        link=str(kwargs.get("link") or "/dashboard/recruitment"),
                        priority=str(kwargs.get("priority") or "normal"),
                        entity={"type": "recruitment", "id": str(kwargs.get("entity_id") or obj.id)},
                        dedupe_key=kwargs.get("dedupe_key") or f"recruitment:{obj.id}",
                    )
        except Exception as e:
            logger.warning("Failed to emit unified notification from create_recruitment_notification: %s", e)

        return obj

    async def list_recruitment_notifications(self, user_uuid: uuid.UUID, limit: int = 50) -> list[RecruitmentNotification]:
        result = await self.session.execute(
            select(RecruitmentNotification)
            .where(RecruitmentNotification.user_id == user_uuid)
            .order_by(RecruitmentNotification.created_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def mark_notification_read(self, notif_uuid: uuid.UUID) -> None:
        await self.session.execute(
            update(RecruitmentNotification)
            .where(RecruitmentNotification.id == notif_uuid)
            .values(is_read=True)
        )

    # ------------------------------------------------------------------
    # Offers List CRUD
    # ------------------------------------------------------------------

    async def list_offers(self, limit: int = 50, offset: int = 0) -> list[Offer]:
        stmt = select(Offer).options(
            selectinload(Offer.application).selectinload(Application.job),
            selectinload(Offer.documents),
        ).order_by(Offer.created_at.desc()).limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count_offers(self) -> int:
        result = await self.session.execute(select(func.count()).select_from(Offer))
        return result.scalar_one()
