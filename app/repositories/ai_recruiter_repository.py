"""AI Recruiter Repository for performing real PostgreSQL aggregated queries for AI Recruiter endpoints."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai_recruitment import (
    AIRecruitmentInterviewSession,
    AIResumeDocument,
    AIScreeningResult,
    CandidateMatchScore,
)
from app.models.recruitment import Application, Candidate, Job

logger = logging.getLogger(__name__)


class AIRecruiterRepository:
    """Repository executing real, tenant-isolated database queries for AI Recruiter endpoints."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_dashboard_kpis(self, company_id: Optional[uuid.UUID] = None) -> Dict[str, Any]:
        """Compute real dynamic dashboard KPIs from PostgreSQL database (no synthetic fallbacks)."""
        job_stmt = select(func.count(Job.id)).where(
            Job.is_deleted == False,  # noqa: E712
            Job.status.in_(["PUBLISHED", "ACTIVE", "OPEN"]),
        )
        if company_id is not None:
            job_stmt = job_stmt.where(Job.company_id == company_id)
        open_roles = (await self.session.execute(job_stmt)).scalar() or 0

        # Real candidates screened within tenant
        screened_stmt = (
            select(func.count(func.distinct(AIResumeDocument.candidate_id)))
            .join(Candidate, AIResumeDocument.candidate_id == Candidate.id)
            .where(AIResumeDocument.parse_status == "COMPLETED")
        )
        if company_id is not None:
            screened_stmt = screened_stmt.where(Candidate.company_id == company_id)
        candidates_screened = (await self.session.execute(screened_stmt)).scalar() or 0

        # Real Top Matches (supports 0..100 or 0.0..1.0 normalized scores)
        match_stmt = select(func.count(CandidateMatchScore.id)).where(
            or_(
                CandidateMatchScore.overall_match_score >= 75.0,
                and_(CandidateMatchScore.overall_match_score <= 1.0, CandidateMatchScore.overall_match_score >= 0.75),
            )
        )
        if company_id is not None:
            match_stmt = match_stmt.join(Job, CandidateMatchScore.job_id == Job.id).where(Job.company_id == company_id)
        top_matches = (await self.session.execute(match_stmt)).scalar() or 0

        # Real Average Time To Hire in days (0.0 when no hires yet)
        hire_stmt = select(
            func.avg(func.extract("epoch", Application.updated_at - Application.created_at) / 86400.0)
        ).where(Application.status.in_(["HIRED", "OFFER_ACCEPTED", "EMPLOYEE_CREATED"]))
        if company_id is not None:
            hire_stmt = hire_stmt.join(Job, Application.job_id == Job.id).where(Job.company_id == company_id)
        avg_time = (await self.session.execute(hire_stmt)).scalar()

        avg_time_days = round(max(0.0, float(avg_time)), 1) if avg_time is not None else 0.0

        return {
            "open_roles": int(open_roles),
            "candidates_screened": int(candidates_screened),
            "top_matches": int(top_matches),
            "average_time_to_hire": avg_time_days,
        }

    async def get_candidate_funnel(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        job_id: Optional[uuid.UUID] = None,
        department: Optional[str] = None,
        location: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Compute genuine weekly candidate funnel metrics from database rows only (empty list when empty)."""
        eight_weeks_ago = datetime.now(timezone.utc) - timedelta(weeks=8)
        week_bucket = func.date_trunc("week", Application.created_at).label("week_start")

        stmt = (
            select(
                week_bucket,
                func.count(func.distinct(Application.id)).label("total_applied"),
                func.count(func.distinct(case((Application.status.in_(["UNDER_REVIEW", "SCREENED", "SHORTLISTED", "INTERVIEW_SCHEDULED", "INTERVIEW_COMPLETED", "SELECTED", "OFFER_SENT", "OFFER_ACCEPTED", "EMPLOYEE_CREATED"]), Application.id)))).label("screened"),
                func.count(func.distinct(case((Application.status.in_(["SHORTLISTED", "INTERVIEW_SCHEDULED", "INTERVIEW_COMPLETED", "SELECTED", "OFFER_SENT", "OFFER_ACCEPTED", "EMPLOYEE_CREATED"]), Application.id)))).label("shortlisted"),
                func.count(func.distinct(case((Application.status.in_(["INTERVIEW_SCHEDULED", "INTERVIEW_COMPLETED", "SELECTED", "OFFER_SENT", "OFFER_ACCEPTED", "EMPLOYEE_CREATED"]), Application.id)))).label("interviewed"),
                func.count(func.distinct(case((Application.status.in_(["SELECTED", "OFFER_SENT", "OFFER_ACCEPTED", "EMPLOYEE_CREATED"]), Application.id)))).label("selected"),
                func.count(func.distinct(case((Application.status.in_(["REJECTED", "OFFER_REJECTED"]), Application.id)))).label("rejected"),
                func.count(func.distinct(case((Application.status.in_(["OFFER_SENT", "OFFER_ACCEPTED", "OFFER_REJECTED", "EMPLOYEE_CREATED"]), Application.id)))).label("offer_sent"),
                func.count(func.distinct(case((Application.status.in_(["OFFER_ACCEPTED", "EMPLOYEE_CREATED"]), Application.id)))).label("offer_accepted"),
            )
            .join(Job, Application.job_id == Job.id)
            .where(Application.created_at >= eight_weeks_ago, Job.is_deleted == False)  # noqa: E712
        )

        if company_id is not None:
            stmt = stmt.where(Job.company_id == company_id)
        if job_id is not None:
            stmt = stmt.where(Job.id == job_id)
        if department:
            stmt = stmt.where(Job.department.ilike(f"%{department}%"))
        if location:
            stmt = stmt.where(Job.location.ilike(f"%{location}%"))

        stmt = stmt.group_by(week_bucket).order_by(week_bucket.asc())
        rows = (await self.session.execute(stmt)).all()

        result: List[Dict[str, Any]] = []
        for idx, row in enumerate(rows):
            w_label = f"W{idx + 1}"
            if row.week_start:
                try:
                    w_label = row.week_start.strftime("%Y-%m-%d")
                except Exception:
                    pass
            result.append(
                {
                    "week": w_label,
                    "applied": int(row.total_applied or 0),
                    "screened": int(row.screened or 0),
                    "shortlisted": int(row.shortlisted or 0),
                    "interviewed": int(row.interviewed or 0),
                    "selected": int(row.selected or 0),
                    "rejected": int(row.rejected or 0),
                    "offer_sent": int(row.offer_sent or 0),
                    "offer_accepted": int(row.offer_accepted or 0),
                }
            )
        return result

    async def get_match_distribution(self, company_id: Optional[uuid.UUID] = None) -> Dict[str, int]:
        """Compute genuine match score distribution across 5 bands (zeros when no match records exist)."""
        stmt = select(CandidateMatchScore.overall_match_score).join(Job, CandidateMatchScore.job_id == Job.id)
        if company_id is not None:
            stmt = stmt.where(Job.company_id == company_id)

        scores = (await self.session.execute(stmt)).scalars().all()
        b_90_100 = b_80_89 = b_70_79 = b_60_69 = below_60 = 0

        for raw_score in scores:
            s = float(raw_score)
            if 0.0 < s <= 1.0:
                s *= 100.0
            if s >= 90.0:
                b_90_100 += 1
            elif s >= 80.0:
                b_80_89 += 1
            elif s >= 70.0:
                b_70_79 += 1
            elif s >= 60.0:
                b_60_69 += 1
            else:
                below_60 += 1

        return {
            "band_90_100": b_90_100,
            "band_80_89": b_80_89,
            "band_70_79": b_70_79,
            "band_60_69": b_60_69,
            "below_60": below_60,
        }

    async def get_analytics(self, company_id: Optional[uuid.UUID] = None) -> Dict[str, Any]:
        """Compute genuine recruitment analytics from database records (no synthetic datasets)."""
        hire_statuses = ["HIRED", "OFFER_ACCEPTED", "EMPLOYEE_CREATED"]
        time_stmt = (
            select(func.avg(func.extract("epoch", Application.updated_at - Application.created_at) / 86400.0))
            .join(Job, Application.job_id == Job.id)
            .where(Application.status.in_(hire_statuses))
        )
        if company_id is not None:
            time_stmt = time_stmt.where(Job.company_id == company_id)

        t_hire = (await self.session.execute(time_stmt)).scalar()
        time_to_hire = round(max(0.0, float(t_hire)), 1) if t_hire is not None else 0.0
        time_to_fill = time_to_hire

        # Source of hire
        source_stmt = (
            select(Candidate.source, func.count(func.distinct(Application.id)))
            .join(Candidate, Application.candidate_id == Candidate.id)
            .join(Job, Application.job_id == Job.id)
            .where(Job.is_deleted == False)  # noqa: E712
        )
        if company_id is not None:
            source_stmt = source_stmt.where(Job.company_id == company_id)
        source_stmt = source_stmt.group_by(Candidate.source)
        source_res = (await self.session.execute(source_stmt)).all()
        source_of_hire = [
            {"source": row[0] or "Career Portal", "count": int(row[1] or 0)}
            for row in source_res
            if row[1]
        ]

        # Department-wise applications
        dept_stmt = (
            select(Job.department, func.count(func.distinct(Application.id)))
            .join(Application, Application.job_id == Job.id)
            .where(Job.is_deleted == False)  # noqa: E712
        )
        if company_id is not None:
            dept_stmt = dept_stmt.where(Job.company_id == company_id)
        dept_stmt = dept_stmt.group_by(Job.department)
        dept_res = (await self.session.execute(dept_stmt)).all()
        dept_hiring = [
            {"department": row[0] or "Unassigned", "count": int(row[1] or 0)}
            for row in dept_res
            if row[1]
        ]

        # Real monthly hiring trend
        month_bucket = func.date_trunc("month", Application.updated_at).label("month_start")
        trend_stmt = (
            select(month_bucket, func.count(func.distinct(Application.id)))
            .join(Job, Application.job_id == Job.id)
            .where(Application.status.in_(hire_statuses))
        )
        if company_id is not None:
            trend_stmt = trend_stmt.where(Job.company_id == company_id)
        trend_stmt = trend_stmt.group_by(month_bucket).order_by(month_bucket.asc())
        trend_res = (await self.session.execute(trend_stmt)).all()
        hiring_trend = [
            {
                "month": row[0].strftime("%b %Y") if row[0] else "Unknown",
                "hires": int(row[1] or 0),
            }
            for row in trend_res
        ]

        # Real Offer acceptance rate (0.0 when no offers issued)
        offers_sent_stmt = (
            select(func.count(func.distinct(Application.id)))
            .join(Job, Application.job_id == Job.id)
            .where(Application.status.in_(["OFFER_SENT", "OFFER_ACCEPTED", "OFFER_REJECTED", "EMPLOYEE_CREATED"]))
        )
        if company_id is not None:
            offers_sent_stmt = offers_sent_stmt.where(Job.company_id == company_id)
        offers_sent = (await self.session.execute(offers_sent_stmt)).scalar() or 0

        offers_accepted_stmt = (
            select(func.count(func.distinct(Application.id)))
            .join(Job, Application.job_id == Job.id)
            .where(Application.status.in_(["OFFER_ACCEPTED", "EMPLOYEE_CREATED"]))
        )
        if company_id is not None:
            offers_accepted_stmt = offers_accepted_stmt.where(Job.company_id == company_id)
        offers_accepted = (await self.session.execute(offers_accepted_stmt)).scalar() or 0
        acceptance_rate = round((offers_accepted / offers_sent * 100.0), 1) if offers_sent > 0 else 0.0

        # Real Interview success rate (0.0 when no sessions recorded)
        interviews_total_stmt = select(func.count(AIRecruitmentInterviewSession.id)).join(Job, AIRecruitmentInterviewSession.job_id == Job.id)
        if company_id is not None:
            interviews_total_stmt = interviews_total_stmt.where(Job.company_id == company_id)
        int_total = (await self.session.execute(interviews_total_stmt)).scalar() or 0

        interviews_pass_stmt = (
            select(func.count(AIRecruitmentInterviewSession.id))
            .join(Job, AIRecruitmentInterviewSession.job_id == Job.id)
            .where(AIRecruitmentInterviewSession.overall_interview_score >= 65.0)
        )
        if company_id is not None:
            interviews_pass_stmt = interviews_pass_stmt.where(Job.company_id == company_id)
        int_pass = (await self.session.execute(interviews_pass_stmt)).scalar() or 0
        interview_success_rate = round((int_pass / int_total * 100.0), 1) if int_total > 0 else 0.0

        return {
            "time_to_hire_days": time_to_hire,
            "time_to_fill_days": time_to_fill,
            "source_of_hire": source_of_hire,
            "department_wise_hiring": dept_hiring,
            "hiring_trend": hiring_trend,
            "offer_acceptance_rate": acceptance_rate,
            "interview_success_rate": interview_success_rate,
        }

    async def get_candidate_by_id(self, candidate_id: uuid.UUID, company_id: Optional[uuid.UUID] = None) -> Candidate | None:
        """Fetch candidate by ID scoped strictly to caller's company_id when supplied."""
        stmt = select(Candidate).where(Candidate.id == candidate_id)
        if company_id is not None:
            stmt = stmt.where(
                or_(
                    Candidate.company_id == company_id,
                    and_(
                        Candidate.company_id.is_(None),
                        or_(
                            Candidate.applications.any(Application.company_id == company_id),
                            Candidate.applications.any(Application.job_id.in_(select(Job.id).where(Job.company_id == company_id))),
                        ),
                    ),
                )
            )
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_latest_candidate_match(self, candidate_id: uuid.UUID, company_id: Optional[uuid.UUID] = None) -> CandidateMatchScore | None:
        """Fetch latest candidate match score record."""
        stmt = select(CandidateMatchScore).where(CandidateMatchScore.candidate_id == candidate_id)
        if company_id is not None:
            stmt = stmt.join(Job, CandidateMatchScore.job_id == Job.id).where(Job.company_id == company_id)
        stmt = stmt.order_by(CandidateMatchScore.created_at.desc()).limit(1)
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_latest_candidate_screening(self, candidate_id: uuid.UUID, company_id: Optional[uuid.UUID] = None) -> AIScreeningResult | None:
        """Fetch latest candidate screening result."""
        stmt = (
            select(AIScreeningResult)
            .join(Application, AIScreeningResult.application_id == Application.id)
            .where(Application.candidate_id == candidate_id)
        )
        if company_id is not None:
            stmt = stmt.where(Application.company_id == company_id)
        stmt = stmt.order_by(AIScreeningResult.created_at.desc()).limit(1)
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_latest_resume_document(self, candidate_id: uuid.UUID) -> AIResumeDocument | None:
        """Fetch latest resume document for candidate."""
        stmt = (
            select(AIResumeDocument)
            .where(AIResumeDocument.candidate_id == candidate_id)
            .order_by(AIResumeDocument.created_at.desc())
            .limit(1)
        )
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()
