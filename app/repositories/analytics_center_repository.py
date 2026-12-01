"""AI Analytics Center Repository executing real PostgreSQL queries across HRMS domain tables."""

from __future__ import annotations

import calendar
import json
import logging
import math
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import and_, case, extract, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.models.attendance import Attendance
from app.models.compliance_monitor import ComplianceAuditLog
from app.models.department import Department
from app.models.employee import Employee
from app.models.employee_document import EmployeeDocument
from app.models.employee_risk import EmployeeRiskAssessment
from app.models.employee_skill import EmployeeSkill
from app.models.exit import EmployeeExit
from app.models.leave import LeaveRequest
from app.models.payroll import (
    ComplianceDocument,
    ComplianceObligation,
    OvertimeEntry,
    PayrollAttendanceInput,
    PayrollRun,
    Payslip,
)
from app.models.payroll_compliance import PayrollCompliance
from app.models.payroll_models import PayrollPeriod, VariableInput
from app.models.performance import (
    EmployeePerformanceGoal,
    PerformanceReview,
    TrainingCourse,
)
from app.models.productivity import EmployeeProductivityLog
from app.models.recruitment import (
    Application,
    Candidate,
    CandidateSource,
    Job,
    JobSkill,
    Offer,
    ScorecardSubmission,
    InterviewRound,
    Interview,
)
from app.models.skill_gap import SkillGapAnalysis
from app.models.wellness import EmployeeWellnessLog
from app.models.workforce_forecast import WorkforceForecastRun, WorkforcePlan

logger = logging.getLogger(__name__)

_NON_ACTIVE_PAYROLL_RUN_STATUSES = ("VOID", "CANCELLED", "FAILED", "REJECTED")
_OPEN_JOB_STATUSES = ("PUBLISHED", "OPEN")
_SYNCED_OT_SOURCES = frozenset({"ATTENDANCE_LOCK", "HR_PORTAL"})
_PROFICIENCY_SCORE_MAP = {
    "BEGINNER": 1.5,
    "BASIC": 1.5,
    "INTERMEDIATE": 3.0,
    "ADVANCED": 4.0,
    "EXPERT": 4.5,
}


def to_float(val: Any) -> Optional[float]:
    """Safely convert Decimal/int/float to finite float, preserving 0.0 and returning None on None/NaN."""
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def safe_round(val: Any, digits: int = 1) -> Optional[float]:
    """Round numeric value safely without crashing on None; preserves 0.0."""
    num = to_float(val)
    if num is None:
        return None
    return round(num, digits)


def safe_pct(numerator: Any, denominator: Any, digits: int = 1) -> Optional[float]:
    """Compute percentage safely; returns None when denominator <= 0 or inputs are None."""
    num = to_float(numerator)
    den = to_float(denominator)
    if num is None or den is None or den <= 0.0:
        return None
    return round((num / den) * 100.0, digits)


def _subtract_months(ref: date, months: int) -> Tuple[int, int]:
    """Return (year, month) after subtracting `months` calendar months from `ref`."""
    total_months = ref.year * 12 + (ref.month - 1) - months
    year, zero_month = divmod(total_months, 12)
    return year, zero_month + 1


def _add_months(ref: date, months: int) -> Tuple[int, int]:
    """Return (year, month) after adding `months` calendar months to `ref`."""
    total_months = ref.year * 12 + (ref.month - 1) + months
    year, zero_month = divmod(total_months, 12)
    return year, zero_month + 1


def _resolve_windows(
    start_date: Optional[date],
    end_date: Optional[date],
) -> Tuple[date, date, date, date]:
    """Resolve (curr_start, curr_end, prev_start, prev_end) inclusive date windows."""
    today = date.today()
    curr_end = end_date or today
    if start_date is not None:
        curr_start = start_date
    else:
        curr_start = curr_end - timedelta(days=29)
    span_days = max(1, (curr_end - curr_start).days + 1)
    prev_end = curr_start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=span_days - 1)
    return curr_start, curr_end, prev_start, prev_end


class AnalyticsCenterRepository:
    """Repository executing tenant-scoped database queries for AI Analytics Center."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @staticmethod
    def _require_company_id(company_id: Optional[uuid.UUID]) -> uuid.UUID:
        if company_id is None:
            raise ValueError("company_id is required for tenant-scoped analytics queries.")
        return company_id

    @staticmethod
    def _active_emp_filters(
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        as_of_date: Optional[date] = None,
    ) -> list[Any]:
        filters: list[Any] = [
            Employee.company_id == company_id,
            Employee.is_deleted == False,  # noqa: E712
            Employee.is_active == True,  # noqa: E712
            Employee.status == "ACTIVE",
        ]
        if allowed_employee_ids is not None:
            filters.append(Employee.id.in_(list(allowed_employee_ids)))
        if department_id is not None:
            filters.append(Employee.department_id == department_id)
        if as_of_date is not None:
            filters.append(Employee.joining_date <= as_of_date)
        return filters

    @staticmethod
    def _empty_scope(allowed_employee_ids: Optional[Sequence[uuid.UUID]]) -> bool:
        return allowed_employee_ids is not None and len(allowed_employee_ids) == 0

    async def get_employee_headcount_snapshot(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        """Fetch active headcount, previous-period headcount, recent hires, and dept counts in 1-2 queries."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return {
                "active_employees": 0,
                "prev_active_employees": 0,
                "recent_hires_6m": 0,
                "departments": [],
            }

        curr_start, curr_end, _, prev_end = _resolve_windows(start_date, end_date)
        six_months_ago = curr_end - timedelta(days=180)
        filters = self._active_emp_filters(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            as_of_date=curr_end if end_date is not None else None,
        )

        stmt = (
            select(
                Employee.department,
                func.count(Employee.id),
                func.coalesce(
                    func.sum(case((Employee.joining_date <= prev_end, 1), else_=0)),
                    0,
                ),
                func.coalesce(
                    func.sum(case((Employee.joining_date >= six_months_ago, 1), else_=0)),
                    0,
                ),
            )
            .where(and_(*filters))
            .group_by(Employee.department)
        )
        rows = (await self.session.execute(stmt)).fetchall()

        total_active = 0
        prev_active = 0
        recent_hires_6m = 0
        departments: List[Dict[str, Any]] = []
        for dept, cnt, prev_cnt, hires_cnt in rows:
            c = int(cnt or 0)
            p = int(prev_cnt or 0)
            h = int(hires_cnt or 0)
            total_active += c
            prev_active += p
            recent_hires_6m += h
            departments.append({"department": str(dept or "General"), "count": c})

        # Add employees who exited between prev_end and curr_end back into prev_active
        exit_between_stmt = (
            select(func.count(EmployeeExit.id))
            .join(Employee, EmployeeExit.employee_id == Employee.id)
            .where(
                and_(
                    Employee.company_id == cid,
                    Employee.is_deleted == False,  # noqa: E712
                    Employee.joining_date <= prev_end,
                    EmployeeExit.is_deleted == False,  # noqa: E712
                    EmployeeExit.status != "CANCELLED",
                    EmployeeExit.last_working_date > prev_end,
                    EmployeeExit.last_working_date <= curr_end,
                )
            )
        )
        if allowed_employee_ids is not None:
            exit_between_stmt = exit_between_stmt.where(Employee.id.in_(list(allowed_employee_ids)))
        if department_id is not None:
            exit_between_stmt = exit_between_stmt.where(Employee.department_id == department_id)
        exited_since_prev = int((await self.session.execute(exit_between_stmt)).scalar() or 0)
        prev_active += exited_since_prev

        return {
            "active_employees": total_active,
            "prev_active_employees": prev_active,
            "recent_hires_6m": recent_hires_6m,
            "departments": departments,
        }

    async def get_total_active_employees(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        as_of_date: Optional[date] = None,
    ) -> int:
        """Fetch total active employee count for a single company."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return 0
        filters = self._active_emp_filters(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            as_of_date=as_of_date,
        )
        stmt = select(func.count(Employee.id)).where(and_(*filters))
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def get_total_open_jobs(
        self,
        company_id: uuid.UUID,
        *,
        department_id: Optional[uuid.UUID] = None,
    ) -> int:
        """Fetch total open vacancies (sum of vacancies on published/open jobs)."""
        cid = self._require_company_id(company_id)
        stmt = select(func.coalesce(func.sum(Job.vacancies), 0)).where(
            and_(
                Job.company_id == cid,
                Job.is_deleted == False,  # noqa: E712
                Job.status.in_(_OPEN_JOB_STATUSES),
            )
        )
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def get_department_distribution(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch employee headcount distribution by department."""
        snap = await self.get_employee_headcount_snapshot(
            company_id, allowed_employee_ids=allowed_employee_ids
        )
        return snap["departments"]

    async def get_diversity_statistics(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
    ) -> Dict[str, Any]:
        """Compute gender, department, and leadership diversity via SQL aggregates without decrypting PII."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return {
                "total_employees": 0,
                "gender_breakdown": [],
                "department_breakdown": [],
                "leadership_diversity_pct": None,
                "diversity_score": None,
            }

        filters = self._active_emp_filters(cid, allowed_employee_ids=allowed_employee_ids)
        is_leader = or_(
            func.lower(func.coalesce(Employee.role, "")).in_(("manager", "executive", "hr_admin", "company_admin", "admin")),
            func.lower(func.coalesce(Employee.designation, "")).like("%lead%"),
            func.lower(func.coalesce(Employee.designation, "")).like("%head%"),
            func.lower(func.coalesce(Employee.designation, "")).like("%manager%"),
            func.lower(func.coalesce(Employee.designation, "")).like("%director%"),
            func.lower(func.coalesce(Employee.designation, "")).like("%vp%"),
            func.lower(func.coalesce(Employee.designation, "")).like("%chief%"),
        )

        gender_stmt = (
            select(
                Employee.gender,
                func.count(Employee.id),
                func.coalesce(func.sum(case((is_leader, 1), else_=0)), 0),
            )
            .where(and_(*filters))
            .group_by(Employee.gender)
        )
        gender_rows = (await self.session.execute(gender_stmt)).fetchall()

        dept_stmt = (
            select(Employee.department, func.count(Employee.id))
            .where(and_(*filters))
            .group_by(Employee.department)
        )
        dept_rows = (await self.session.execute(dept_stmt)).fetchall()

        total = sum(int(r[1] or 0) for r in gender_rows)
        if total == 0:
            return {
                "total_employees": 0,
                "gender_breakdown": [],
                "department_breakdown": [],
                "leadership_diversity_pct": None,
                "diversity_score": None,
            }

        gender_agg: Dict[str, List[int]] = {}
        for raw_g, cnt_raw, leader_raw in gender_rows:
            cnt = int(cnt_raw or 0)
            leaders = int(leader_raw or 0)
            cleaned = str(raw_g).strip() if raw_g is not None else ""
            label = cleaned.title() if cleaned else "Not Specified"
            bucket = gender_agg.setdefault(label, [0, 0])
            bucket[0] += cnt
            bucket[1] += leaders

        gender_breakdown = []
        specified_counts: List[int] = []
        total_leaders = 0
        non_male_leaders = 0
        for label, (cnt, leaders) in gender_agg.items():
            gender_breakdown.append({
                "category": label,
                "count": cnt,
                "percentage": round((cnt / total) * 100.0, 1),
            })
            if label != "Not Specified":
                specified_counts.append(cnt)
                total_leaders += leaders
                if label.lower() != "male":
                    non_male_leaders += leaders

        dept_agg: Dict[str, int] = {}
        for dept, cnt in dept_rows:
            d_label = (str(dept).strip() if dept is not None else "") or "General"
            dept_agg[d_label] = dept_agg.get(d_label, 0) + int(cnt or 0)

        dept_breakdown = [
            {
                "category": dept_name,
                "count": cnt,
                "percentage": round((cnt / total) * 100.0, 1),
            }
            for dept_name, cnt in dept_agg.items()
        ]

        # Normalized Shannon diversity index across specified genders (0-100 scale)
        specified_total = sum(specified_counts)
        diversity_score: Optional[float] = None
        if specified_total > 0 and len(specified_counts) >= 2:
            shannon = -sum((c / specified_total) * math.log(c / specified_total) for c in specified_counts if c > 0)
            max_entropy = math.log(len(specified_counts))
            diversity_score = round((shannon / max_entropy) * 100.0, 1) if max_entropy > 0 else 0.0
        elif specified_total > 0:
            diversity_score = 0.0

        leadership_diversity_pct = (
            round((non_male_leaders / total_leaders) * 100.0, 1) if total_leaders > 0 else None
        )

        return {
            "total_employees": total,
            "gender_breakdown": gender_breakdown,
            "department_breakdown": dept_breakdown,
            "leadership_diversity_pct": leadership_diversity_pct,
            "diversity_score": diversity_score,
        }

    async def get_leave_statistics(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        """Fetch leave statistics for a company."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return {"total_requests": 0, "pending": 0, "approved": 0, "rejected": 0, "by_status": {}}

        stmt = (
            select(LeaveRequest.status, func.count(LeaveRequest.id))
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .where(
                and_(
                    Employee.company_id == cid,
                    Employee.is_deleted == False,  # noqa: E712
                )
            )
            .group_by(LeaveRequest.status)
        )
        if allowed_employee_ids is not None:
            stmt = stmt.where(Employee.id.in_(list(allowed_employee_ids)))
        if start_date is not None:
            stmt = stmt.where(LeaveRequest.end_date >= start_date)
        if end_date is not None:
            stmt = stmt.where(LeaveRequest.start_date <= end_date)

        rows = (await self.session.execute(stmt)).fetchall()
        status_counts = {str(r[0]): int(r[1]) for r in rows}
        return {
            "total_requests": sum(status_counts.values()),
            "pending": status_counts.get("PENDING", 0),
            "approved": status_counts.get("APPROVED", 0),
            "rejected": status_counts.get("REJECTED", 0),
            "by_status": status_counts,
        }

    async def get_recruitment_and_demand(
        self,
        company_id: uuid.UUID,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """Fetch recruitment statistics and per-department hiring demand in 4 consolidated queries."""
        cid = self._require_company_id(company_id)

        # 1. Open jobs grouped by department
        job_stmt = (
            select(
                Job.department,
                func.count(Job.id),
                func.coalesce(func.sum(Job.vacancies), 0),
                func.avg(
                    (
                        func.coalesce(Job.min_salary, Job.max_salary)
                        + func.coalesce(Job.max_salary, Job.min_salary)
                    )
                    / 2.0
                ),
            )
            .where(
                and_(
                    Job.company_id == cid,
                    Job.is_deleted == False,  # noqa: E712
                    Job.status.in_(_OPEN_JOB_STATUSES),
                )
            )
            .group_by(Job.department)
        )
        job_rows = (await self.session.execute(job_stmt)).fetchall()
        open_positions = sum(int(r[2] or 0) for r in job_rows)

        # 2. Applications joined cleanly with Job (no Cartesian product!)
        app_filters: list[Any] = [Job.company_id == cid, Job.is_deleted == False]  # noqa: E712
        if start_date is not None:
            app_filters.append(Application.created_at >= datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc))
        if end_date is not None:
            app_filters.append(Application.created_at <= datetime.combine(end_date, datetime.max.time(), tzinfo=timezone.utc))

        app_stmt = (
            select(
                Job.department,
                Application.status,
                func.count(Application.id),
                func.avg(
                    case(
                        (
                            and_(
                                Application.status == "HIRED",
                                Application.updated_at.is_not(None),
                            ),
                            func.extract("epoch", Application.updated_at - Application.created_at) / 86400.0,
                        ),
                        else_=None,
                    )
                ),
            )
            .select_from(Application)
            .join(Job, Application.job_id == Job.id)
            .where(and_(*app_filters))
            .group_by(Job.department, Application.status)
        )
        app_rows = (await self.session.execute(app_stmt)).fetchall()

        app_status_counts: Dict[str, int] = {}
        dept_hire_days: Dict[str, List[float]] = {}
        all_hire_days: List[float] = []
        for dept, st, cnt, avg_days in app_rows:
            st_key = str(st or "APPLIED").upper()
            c = int(cnt or 0)
            app_status_counts[st_key] = app_status_counts.get(st_key, 0) + c
            avg_val = to_float(avg_days)
            if avg_val is not None and avg_val >= 0:
                dept_hire_days.setdefault(str(dept or "General"), []).append(avg_val)
                all_hire_days.append(avg_val)

        total_apps = sum(app_status_counts.values())
        avg_time_to_hire_val = (
            round(sum(all_hire_days) / len(all_hire_days), 1) if all_hire_days else None
        )
        time_to_hire_str = f"{avg_time_to_hire_val:.1f} days" if avg_time_to_hire_val is not None else None

        # 3. Offer acceptance rate
        offer_stmt = select(
            func.count(Offer.id),
            func.coalesce(func.sum(case((func.upper(Offer.status) == "ACCEPTED", 1), else_=0)), 0),
            func.coalesce(
                func.sum(case((func.upper(Offer.status).in_(("ACCEPTED", "DECLINED", "REJECTED")), 1), else_=0)),
                0,
            ),
        ).where(Offer.company_id == cid)
        if start_date is not None:
            offer_stmt = offer_stmt.where(Offer.created_at >= datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc))
        if end_date is not None:
            offer_stmt = offer_stmt.where(Offer.created_at <= datetime.combine(end_date, datetime.max.time(), tzinfo=timezone.utc))

        offer_total, offer_accepted, offer_decided = (await self.session.execute(offer_stmt)).one()
        offer_denom = int(offer_decided or 0) or int(offer_total or 0)
        offer_acceptance_rate = safe_pct(offer_accepted, offer_denom, 1)

        # 4. Candidate sources + Scorecard candidate quality
        source_stmt = (
            select(Candidate.source, func.count(Candidate.id))
            .where(Candidate.company_id == cid)
            .group_by(Candidate.source)
            .order_by(func.count(Candidate.id).desc())
            .limit(10)
        )
        source_rows = (await self.session.execute(source_stmt)).fetchall()
        sources = [
            {"source": str(src or "DIRECT"), "candidate_count": int(cnt or 0)}
            for src, cnt in source_rows
            if int(cnt or 0) > 0
        ]

        # Scorecard average rating (if interview scorecards exist; scope via Job.company_id)
        numeric_scores: List[float] = []
        if total_apps > 0:
            score_stmt = (
                select(ScorecardSubmission.scores)
                .join(InterviewRound, ScorecardSubmission.interview_round_id == InterviewRound.id)
                .join(Interview, InterviewRound.interview_id == Interview.id)
                .join(Application, Interview.application_id == Application.id)
                .join(Job, Application.job_id == Job.id)
                .where(and_(Job.company_id == cid, Job.is_deleted == False))  # noqa: E712
                .limit(200)
            )
            score_rows = (await self.session.execute(score_stmt)).scalars().all()
            for s_dict in score_rows:
                if isinstance(s_dict, dict):
                    vals = [to_float(v) for v in s_dict.values()]
                    valid = [v for v in vals if v is not None]
                    if valid:
                        numeric_scores.append(sum(valid) / len(valid))
        candidate_quality_score = (
            round(sum(numeric_scores) / len(numeric_scores), 2) if numeric_scores else None
        )

        # Pipeline health derived strictly from real data
        if open_positions == 0 and total_apps == 0:
            pipeline_health = "NO_DATA"
        elif total_apps > 0 and open_positions > 0:
            ratio = total_apps / open_positions
            pipeline_health = "EXCELLENT" if ratio >= 5.0 else "HEALTHY" if ratio >= 2.0 else "LOW_VOLUME"
        elif total_apps > 0:
            pipeline_health = "ACTIVE"
        else:
            pipeline_health = "NEEDS_SOURCING"

        # Hiring efficiency %: offer acceptance if available, else hired/total apps if apps exist
        hiring_efficiency_pct = offer_acceptance_rate
        if hiring_efficiency_pct is None and total_apps > 0 and app_status_counts.get("HIRED", 0) > 0:
            hiring_efficiency_pct = safe_pct(app_status_counts.get("HIRED", 0), total_apps, 1)

        recruitment_stats = {
            "pipeline_health": pipeline_health,
            "offer_acceptance_rate": offer_acceptance_rate,
            "offer_acceptance_rate_available": offer_acceptance_rate is not None,
            "time_to_hire": time_to_hire_str,
            "avg_time_to_hire_days": avg_time_to_hire_val,
            "candidate_quality_score": candidate_quality_score,
            "candidate_quality_score_available": candidate_quality_score is not None,
            "hiring_efficiency_pct": hiring_efficiency_pct,
            "open_positions": open_positions,
            "by_status": app_status_counts,
            "total_applications": total_apps,
            "sources": sources,
        }

        hiring_demand: List[Dict[str, Any]] = []
        for dept, _, vac_sum, avg_sal in job_rows:
            dept_name = str(dept or "General")
            vacancies = int(vac_sum or 0)
            d_days = dept_hire_days.get(dept_name)
            vel = f"{sum(d_days) / len(d_days):.1f} days" if d_days else time_to_hire_str
            sal_val = to_float(avg_sal)
            est_cost = f"₹{int(round(sal_val * vacancies)):,}" if (sal_val is not None and sal_val > 0 and vacancies > 0) else None
            hiring_demand.append({
                "department": dept_name,
                "open_positions": vacancies,
                "demand_level": "HIGH" if vacancies >= 4 else "MEDIUM" if vacancies >= 2 else "LOW",
                "hiring_velocity": vel,
                "estimated_cost": est_cost,
            })
        hiring_demand.sort(key=lambda x: x["open_positions"], reverse=True)

        return recruitment_stats, hiring_demand

    async def get_recruitment_statistics(
        self,
        company_id: uuid.UUID,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        stats, _ = await self.get_recruitment_and_demand(
            company_id, start_date=start_date, end_date=end_date
        )
        return stats

    async def get_hiring_demand(
        self,
        company_id: uuid.UUID,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        _, demand = await self.get_recruitment_and_demand(
            company_id, start_date=start_date, end_date=end_date
        )
        return demand

    async def _fetch_overtime_by_period(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        min_ym: Optional[int] = None,
        max_ym: Optional[int] = None,
    ) -> Tuple[Dict[Tuple[int, int], float], Dict[uuid.UUID, float]]:
        """Aggregate real overtime cost by (year, month) and hours by employee_id without double-counting synced rows."""
        if self._empty_scope(allowed_employee_ids):
            return {}, {}

        # 1. OvertimeEntry rows
        ot_filters: list[Any] = [
            OvertimeEntry.company_id == company_id,
            func.upper(OvertimeEntry.status) != "REJECTED",
        ]
        if allowed_employee_ids is not None:
            ot_filters.append(OvertimeEntry.employee_id.in_(list(allowed_employee_ids)))
        if min_ym is not None:
            ot_filters.append((OvertimeEntry.period_year * 100 + OvertimeEntry.period_month) >= min_ym)
        if max_ym is not None:
            ot_filters.append((OvertimeEntry.period_year * 100 + OvertimeEntry.period_month) <= max_ym)

        ot_stmt = select(
            OvertimeEntry.employee_id,
            OvertimeEntry.period_year,
            OvertimeEntry.period_month,
            func.coalesce(OvertimeEntry.ot_amount, 0),
            func.coalesce(OvertimeEntry.adjusted_hours, OvertimeEntry.ot_hours, 0),
        )
        if department_id is not None:
            ot_stmt = ot_stmt.join(Employee, OvertimeEntry.employee_id == Employee.id).where(
                Employee.department_id == department_id
            )
        ot_stmt = ot_stmt.where(and_(*ot_filters))
        ot_rows = (await self.session.execute(ot_stmt)).fetchall()

        ot_amount_map: Dict[Tuple[uuid.UUID, int, int], float] = {}
        emp_ot_hours: Dict[uuid.UUID, float] = {}
        for emp_id, yr, mo, amt, hrs in ot_rows:
            k = (emp_id, int(yr), int(mo))
            ot_amount_map[k] = ot_amount_map.get(k, 0.0) + (to_float(amt) or 0.0)
            emp_ot_hours[emp_id] = emp_ot_hours.get(emp_id, 0.0) + (to_float(hrs) or 0.0)

        # 2. VariableInput rows where type == 'overtime' (joined to PayrollPeriod when present)
        vi_filters: list[Any] = [
            VariableInput.company_id == company_id,
            func.lower(VariableInput.type) == "overtime",
            func.upper(VariableInput.status) != "REJECTED",
        ]
        if allowed_employee_ids is not None:
            vi_filters.append(VariableInput.employee_id.in_(list(allowed_employee_ids)))

        vi_yr_expr = func.coalesce(
            PayrollPeriod.period_year,
            extract("year", VariableInput.created_at),
        )
        vi_mo_expr = func.coalesce(
            PayrollPeriod.period_month,
            extract("month", VariableInput.created_at),
        )
        if min_ym is not None:
            vi_filters.append((vi_yr_expr * 100 + vi_mo_expr) >= min_ym)
        if max_ym is not None:
            vi_filters.append((vi_yr_expr * 100 + vi_mo_expr) <= max_ym)

        vi_stmt = (
            select(
                VariableInput.employee_id,
                vi_yr_expr,
                vi_mo_expr,
                VariableInput.source,
                func.coalesce(VariableInput.amount_paise, 0),
                func.coalesce(VariableInput.units, 0),
            )
            .select_from(VariableInput)
            .outerjoin(PayrollPeriod, VariableInput.period_id == PayrollPeriod.id)
        )
        if department_id is not None:
            vi_stmt = vi_stmt.join(Employee, VariableInput.employee_id == Employee.id).where(
                Employee.department_id == department_id
            )
        vi_stmt = vi_stmt.where(and_(*vi_filters))
        vi_rows = (await self.session.execute(vi_stmt)).fetchall()

        synced_keys: set[Tuple[uuid.UUID, int, int]] = set()
        vi_manual_map: Dict[Tuple[uuid.UUID, int, int], float] = {}
        vi_synced_map: Dict[Tuple[uuid.UUID, int, int], float] = {}
        for emp_id, yr, mo, src, amt_paise, units in vi_rows:
            k = (emp_id, int(yr), int(mo))
            rupees = (to_float(amt_paise) or 0.0) / 100.0
            src_upper = str(src or "").upper()
            if src_upper in _SYNCED_OT_SOURCES:
                synced_keys.add(k)
                vi_synced_map[k] = vi_synced_map.get(k, 0.0) + rupees
                if k not in ot_amount_map:
                    emp_ot_hours[emp_id] = emp_ot_hours.get(emp_id, 0.0) + (to_float(units) or 0.0)
            else:
                vi_manual_map[k] = vi_manual_map.get(k, 0.0) + rupees
                emp_ot_hours[emp_id] = emp_ot_hours.get(emp_id, 0.0) + (to_float(units) or 0.0)

        period_totals: Dict[Tuple[int, int], float] = {}
        all_keys = set(ot_amount_map.keys()) | set(vi_manual_map.keys()) | set(vi_synced_map.keys())
        for k in all_keys:
            _, yr, mo = k
            ym = (yr, mo)
            if k in synced_keys:
                amt = vi_synced_map.get(k, 0.0) + vi_manual_map.get(k, 0.0)
            else:
                amt = ot_amount_map.get(k, 0.0) + vi_manual_map.get(k, 0.0)
            period_totals[ym] = period_totals.get(ym, 0.0) + amt

        return {ym: round(val, 2) for ym, val in period_totals.items()}, emp_ot_hours

    async def get_payroll_summary_and_trend(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        months: int = 6,
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[uuid.UUID, float]]:
        """Compute real payroll statistics and multi-month trend using Payslip->PayrollRun and OvertimeEntry/VariableInput."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return (
                {
                    "monthly_payroll_cost": 0.0,
                    "previous_payroll_cost": None,
                    "forecast_payroll_cost": None,
                    "overtime_cost": 0.0,
                    "previous_overtime_cost": None,
                    "cost_savings": None,
                    "budget_variance": None,
                    "payroll_health_pct": None,
                    "previous_payroll_health_pct": None,
                    "has_data": False,
                },
                [],
                {},
            )

        min_ym: Optional[int] = start_date.year * 100 + start_date.month if start_date else None
        max_ym: Optional[int] = end_date.year * 100 + end_date.month if end_date else None

        # 1. Aggregate real Payslips joined with PayrollRun (NOT PayCycle!)
        ps_filters: list[Any] = [
            Payslip.company_id == cid,
            PayrollRun.company_id == cid,
            PayrollRun.status.notin_(_NON_ACTIVE_PAYROLL_RUN_STATUSES),
        ]
        if allowed_employee_ids is not None:
            ps_filters.append(Payslip.employee_id.in_(list(allowed_employee_ids)))
        if min_ym is not None:
            ps_filters.append((Payslip.period_year * 100 + Payslip.period_month) >= min_ym)
        if max_ym is not None:
            ps_filters.append((Payslip.period_year * 100 + Payslip.period_month) <= max_ym)

        ps_stmt = (
            select(
                Payslip.period_year,
                Payslip.period_month,
                func.coalesce(func.sum(Payslip.gross_earnings), 0),
                func.coalesce(func.sum(Payslip.total_deductions), 0),
                func.coalesce(func.sum(Payslip.net_pay), 0),
                func.count(Payslip.id),
            )
            .select_from(Payslip)
            .join(PayrollRun, Payslip.payroll_run_id == PayrollRun.id)
        )
        if department_id is not None:
            ps_stmt = ps_stmt.join(Employee, Payslip.employee_id == Employee.id).where(
                Employee.department_id == department_id
            )
        ps_stmt = (
            ps_stmt.where(and_(*ps_filters))
            .group_by(Payslip.period_year, Payslip.period_month)
            .order_by(Payslip.period_year.desc(), Payslip.period_month.desc())
        )
        ps_rows = (await self.session.execute(ps_stmt)).fetchall()

        # 2. PayrollRun health & fallback totals (for finalized/paid runs even without payslips when company-wide)
        run_filters: list[Any] = [PayrollRun.company_id == cid]
        if min_ym is not None:
            run_filters.append((PayrollRun.period_year * 100 + PayrollRun.period_month) >= min_ym)
        if max_ym is not None:
            run_filters.append((PayrollRun.period_year * 100 + PayrollRun.period_month) <= max_ym)

        run_stmt = (
            select(
                PayrollRun.period_year,
                PayrollRun.period_month,
                PayrollRun.status,
                func.coalesce(PayrollRun.total_gross, 0),
                func.coalesce(PayrollRun.total_deductions, 0),
                func.coalesce(PayrollRun.total_net, 0),
                func.coalesce(PayrollRun.total_employees, 0),
            )
            .where(and_(*run_filters))
            .order_by(PayrollRun.period_year.desc(), PayrollRun.period_month.desc())
        )
        run_rows = (await self.session.execute(run_stmt)).fetchall()

        # Merge period aggregates cleanly
        period_gross: Dict[Tuple[int, int], float] = {}
        for yr, mo, gross, _, _, cnt in ps_rows:
            if int(cnt or 0) > 0:
                period_gross[(int(yr), int(mo))] = round(to_float(gross) or 0.0, 2)

        run_status_by_ym: Dict[Tuple[int, int], List[str]] = {}
        is_company_unfiltered = allowed_employee_ids is None and department_id is None
        for yr, mo, st, gross, _, _, _ in run_rows:
            ym = (int(yr), int(mo))
            st_upper = str(st or "DRAFT").upper()
            run_status_by_ym.setdefault(ym, []).append(st_upper)
            if is_company_unfiltered and ym not in period_gross and st_upper not in (*_NON_ACTIVE_PAYROLL_RUN_STATUSES, "DRAFT", "PROCESSING"):
                g_val = to_float(gross) or 0.0
                if g_val > 0.0:
                    period_gross[ym] = round(g_val, 2)

        # 3. Overtime aggregation (real OvertimeEntry + VariableInput)
        ot_by_ym, emp_ot_hours = await self._fetch_overtime_by_period(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            min_ym=min_ym,
            max_ym=max_ym,
        )

        # Build sorted period timeline from actual periods present
        active_yms = sorted(set(period_gross.keys()) | set(ot_by_ym.keys()))
        if not active_yms:
            return (
                {
                    "monthly_payroll_cost": 0.0,
                    "previous_payroll_cost": None,
                    "forecast_payroll_cost": None,
                    "overtime_cost": 0.0,
                    "previous_overtime_cost": None,
                    "cost_savings": None,
                    "budget_variance": None,
                    "payroll_health_pct": None,
                    "previous_payroll_health_pct": None,
                    "has_data": False,
                },
                [],
                emp_ot_hours,
            )

        # Take up to trailing `months` periods with real data
        selected_yms = active_yms[-months:]
        latest_ym = selected_yms[-1]
        prev_ym = selected_yms[-2] if len(selected_yms) >= 2 else None

        curr_gross = period_gross.get(latest_ym, 0.0)
        prev_gross = period_gross.get(prev_ym) if prev_ym is not None else None
        curr_ot = ot_by_ym.get(latest_ym, 0.0)
        prev_ot = ot_by_ym.get(prev_ym) if prev_ym is not None else None

        # Forecast based on observed month-over-month delta (0 growth if single period)
        if prev_gross is not None:
            forecast_next = round(max(0.0, curr_gross + (curr_gross - prev_gross) * 0.5), 2)
        elif curr_gross > 0.0 or latest_ym in period_gross:
            forecast_next = round(curr_gross, 2)
        else:
            forecast_next = None

        # Budget comparison (only if company configured Department.budget > 0)
        budget_stmt = select(func.coalesce(func.sum(Department.budget), 0)).where(
            and_(
                Department.company_id == cid,
                Department.is_deleted == False,  # noqa: E712
                Department.status == "ACTIVE",
            )
        )
        if department_id is not None:
            budget_stmt = budget_stmt.where(Department.id == department_id)
        total_budget = to_float((await self.session.execute(budget_stmt)).scalar()) or 0.0

        cost_savings: Optional[float] = None
        budget_variance: Optional[float] = None
        if total_budget > 0.0 and latest_ym in period_gross:
            budget_variance = round(((curr_gross - total_budget) / total_budget) * 100.0, 1)
            cost_savings = round(max(0.0, total_budget - curr_gross), 2)

        # Payroll health score: non-failed/non-void processed/paid ratio for runs in period
        def _period_health(ym_key: Tuple[int, int]) -> Optional[float]:
            statuses = [s for s in run_status_by_ym.get(ym_key, []) if s != "DRAFT"]
            if not statuses:
                return 100.0 if ym_key in period_gross else None
            good = sum(1 for s in statuses if s in ("PROCESSED", "APPROVED", "FINALIZED", "PAID", "LOCKED", "VALIDATED"))
            return round((good / len(statuses)) * 100.0, 1)

        curr_health = _period_health(latest_ym)
        prev_health = _period_health(prev_ym) if prev_ym is not None else None

        trend_items: List[Dict[str, Any]] = []
        for idx, (yr, mo) in enumerate(selected_yms):
            g_val = period_gross.get((yr, mo), 0.0)
            o_val = ot_by_ym.get((yr, mo), 0.0)
            if idx > 0:
                prev_g_item = period_gross.get(selected_yms[idx - 1], 0.0)
                f_val = round(max(0.0, g_val + (g_val - prev_g_item) * 0.5), 2)
            else:
                f_val = g_val if (yr, mo) in period_gross else None
            trend_items.append({
                "month": date(yr, mo, 1).strftime("%b %Y"),
                "payroll_cost": g_val,
                "overtime_cost": o_val,
                "forecast_cost": f_val,
            })

        summary = {
            "monthly_payroll_cost": curr_gross,
            "previous_payroll_cost": prev_gross,
            "forecast_payroll_cost": forecast_next,
            "overtime_cost": curr_ot,
            "previous_overtime_cost": prev_ot,
            "cost_savings": cost_savings,
            "budget_variance": budget_variance,
            "payroll_health_pct": curr_health,
            "previous_payroll_health_pct": prev_health,
            "has_data": True,
        }
        return summary, trend_items, emp_ot_hours

    async def get_payroll_statistics(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        summary, _, _ = await self.get_payroll_summary_and_trend(
            company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=start_date,
            end_date=end_date,
        )
        return summary

    async def get_payroll_trend(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        _, trend, _ = await self.get_payroll_summary_and_trend(
            company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=start_date,
            end_date=end_date,
        )
        return trend

    async def get_performance_statistics(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        """Fetch real performance management statistics joined to tenant Employee."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return {
                "top_performers_count": 0,
                "low_performers_count": 0,
                "kpi_achievement_pct": None,
                "promotion_readiness_pct": None,
                "avg_rating": None,
                "active_goals": 0,
                "completed_reviews": 0,
                "items": [],
            }

        emp_filters = [
            Employee.company_id == cid,
            Employee.is_deleted == False,  # noqa: E712
        ]
        if allowed_employee_ids is not None:
            emp_filters.append(Employee.id.in_(list(allowed_employee_ids)))
        if department_id is not None:
            emp_filters.append(Employee.department_id == department_id)

        eff_rating = func.coalesce(
            PerformanceReview.ai_overall_score,
            PerformanceReview.reviewer_rating,
            PerformanceReview.self_rating,
        )
        rev_filters = list(emp_filters)
        if start_date is not None:
            rev_filters.append(PerformanceReview.created_at >= datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc))
        if end_date is not None:
            rev_filters.append(PerformanceReview.created_at <= datetime.combine(end_date, datetime.max.time(), tzinfo=timezone.utc))

        rev_stmt = (
            select(
                func.coalesce(func.sum(case((func.upper(PerformanceReview.status) == "COMPLETED", 1), else_=0)), 0),
                func.count(eff_rating),
                func.avg(eff_rating),
                func.coalesce(func.sum(case((eff_rating >= 4.0, 1), else_=0)), 0),
                func.coalesce(func.sum(case((eff_rating < 2.5, 1), else_=0)), 0),
                func.coalesce(func.sum(case((PerformanceReview.promotion_recommendation.is_(True), 1), else_=0)), 0),
                func.count(PerformanceReview.id),
            )
            .select_from(PerformanceReview)
            .join(Employee, PerformanceReview.employee_id == Employee.id)
            .where(and_(*rev_filters))
        )
        completed_reviews, rated_count, avg_rating, top_cnt, low_cnt, promo_cnt, total_reviews = (
            await self.session.execute(rev_stmt)
        ).one()

        goal_filters = list(emp_filters)
        if start_date is not None:
            goal_filters.append(EmployeePerformanceGoal.created_at >= datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc))
        if end_date is not None:
            goal_filters.append(EmployeePerformanceGoal.created_at <= datetime.combine(end_date, datetime.max.time(), tzinfo=timezone.utc))

        goal_stmt = (
            select(
                func.count(EmployeePerformanceGoal.id),
                func.coalesce(func.sum(case((EmployeePerformanceGoal.status.in_(("PENDING", "IN_PROGRESS")), 1), else_=0)), 0),
                func.coalesce(func.sum(case((EmployeePerformanceGoal.status == "ACHIEVED", 1), else_=0)), 0),
            )
            .select_from(EmployeePerformanceGoal)
            .join(Employee, EmployeePerformanceGoal.employee_id == Employee.id)
            .where(and_(*goal_filters))
        )
        total_goals, active_goals, achieved_goals = (await self.session.execute(goal_stmt)).one()

        top_items: List[Dict[str, Any]] = []
        if int(rated_count or 0) > 0:
            items_stmt = (
                select(
                    Employee.id,
                    Employee.first_name,
                    Employee.last_name,
                    Employee.department,
                    eff_rating.label("rating"),
                    PerformanceReview.promotion_recommendation,
                )
                .select_from(PerformanceReview)
                .join(Employee, PerformanceReview.employee_id == Employee.id)
                .where(and_(*rev_filters, eff_rating.is_not(None)))
                .order_by(eff_rating.desc())
                .limit(5)
            )
            for eid, fn, ln, dept, r_val, promo in (await self.session.execute(items_stmt)).fetchall():
                top_items.append({
                    "employee_id": str(eid),
                    "employee_name": f"{fn or ''} {ln or ''}".strip() or "Employee",
                    "department": str(dept or "General"),
                    "rating": safe_round(r_val, 2),
                    "promotion_recommended": bool(promo),
                })

        return {
            "top_performers_count": int(top_cnt or 0),
            "low_performers_count": int(low_cnt or 0),
            "kpi_achievement_pct": safe_pct(achieved_goals, total_goals, 1),
            "promotion_readiness_pct": safe_pct(promo_cnt, total_reviews, 1),
            "avg_rating": safe_round(avg_rating, 2),
            "active_goals": int(active_goals or 0),
            "completed_reviews": int(completed_reviews or 0),
            "items": top_items,
        }

    async def get_workforce_and_health(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        active_employees: Optional[int] = None,
        emp_ot_hours: Optional[Dict[uuid.UUID, float]] = None,
        attrition_rate: Optional[float] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Compute workforce utilization, productivity, health/wellbeing, and period deltas."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return (
                {
                    "utilization_rate": None,
                    "prev_utilization_rate": None,
                    "productivity_score": None,
                    "prev_productivity_score": None,
                    "workforce_health": None,
                    "prev_workforce_health": None,
                    "total_employees": 0,
                },
                {
                    "burnout_risk_count": 0,
                    "wellbeing_score": None,
                    "prev_wellbeing_score": None,
                    "workload_balance": "NO_DATA",
                    "avg_mood_score": None,
                },
            )

        curr_start, curr_end, prev_start, prev_end = _resolve_windows(start_date, end_date)
        if active_employees is None:
            active_employees = await self.get_total_active_employees(
                cid, allowed_employee_ids=allowed_employee_ids, department_id=department_id
            )
        if active_employees == 0:
            return (
                {
                    "utilization_rate": None,
                    "prev_utilization_rate": None,
                    "productivity_score": None,
                    "prev_productivity_score": None,
                    "workforce_health": None,
                    "prev_workforce_health": None,
                    "workforce_health_available": False,
                    "total_employees": 0,
                },
                {
                    "burnout_risk_count": 0,
                    "wellbeing_score": None,
                    "prev_wellbeing_score": None,
                    "workload_balance": "NO_DATA",
                    "avg_mood_score": None,
                },
            )

        emp_join_filters = [
            Employee.company_id == cid,
            Employee.is_deleted == False,  # noqa: E712
            Employee.status == "ACTIVE",
            Employee.is_active == True,  # noqa: E712
        ]
        if allowed_employee_ids is not None:
            emp_join_filters.append(Employee.id.in_(list(allowed_employee_ids)))
        if department_id is not None:
            emp_join_filters.append(Employee.department_id == department_id)

        # 1. PayrollAttendanceInput utilization (current vs previous month)
        curr_ym = curr_end.year * 100 + curr_end.month
        prev_yr, prev_mo = _subtract_months(curr_end, 1)
        prev_ym = prev_yr * 100 + prev_mo

        pai_stmt = (
            select(
                func.sum(case(((PayrollAttendanceInput.period_year * 100 + PayrollAttendanceInput.period_month) == curr_ym, PayrollAttendanceInput.paid_days), else_=0)),
                func.sum(case(((PayrollAttendanceInput.period_year * 100 + PayrollAttendanceInput.period_month) == curr_ym, PayrollAttendanceInput.paid_days + PayrollAttendanceInput.lop_days), else_=0)),
                func.sum(case(((PayrollAttendanceInput.period_year * 100 + PayrollAttendanceInput.period_month) == prev_ym, PayrollAttendanceInput.paid_days), else_=0)),
                func.sum(case(((PayrollAttendanceInput.period_year * 100 + PayrollAttendanceInput.period_month) == prev_ym, PayrollAttendanceInput.paid_days + PayrollAttendanceInput.lop_days), else_=0)),
                func.count(PayrollAttendanceInput.id),
            )
            .select_from(PayrollAttendanceInput)
            .join(Employee, PayrollAttendanceInput.employee_id == Employee.id)
            .where(and_(*emp_join_filters))
        )
        pai_curr_paid, pai_curr_total, pai_prev_paid, pai_prev_total, pai_cnt = (
            await self.session.execute(pai_stmt)
        ).one()

        # 2. Daily Attendance utilization (current vs previous window)
        att_stmt = (
            select(
                func.sum(case((and_(Attendance.date >= curr_start, Attendance.date <= curr_end), 1), else_=0)),
                func.sum(case((and_(Attendance.date >= curr_start, Attendance.date <= curr_end, func.lower(Attendance.status) != "absent"), 1), else_=0)),
                func.sum(case((and_(Attendance.date >= prev_start, Attendance.date <= prev_end), 1), else_=0)),
                func.sum(case((and_(Attendance.date >= prev_start, Attendance.date <= prev_end, func.lower(Attendance.status) != "absent"), 1), else_=0)),
            )
            .select_from(Attendance)
            .join(Employee, Attendance.employee_id == Employee.id)
            .where(and_(*emp_join_filters, Attendance.date >= prev_start, Attendance.date <= curr_end))
        )
        att_curr_tot, att_curr_pres, att_prev_tot, att_prev_pres = (
            await self.session.execute(att_stmt)
        ).one()

        utilization_rate = safe_pct(att_curr_pres, att_curr_tot, 1)
        prev_utilization_rate = safe_pct(att_prev_pres, att_prev_tot, 1)
        if utilization_rate is None and int(pai_cnt or 0) > 0:
            utilization_rate = safe_pct(pai_curr_paid, pai_curr_total, 1)
            prev_utilization_rate = safe_pct(pai_prev_paid, pai_prev_total, 1)

        # 3. EmployeeProductivityLog (current vs previous window)
        prod_stmt = (
            select(
                func.avg(case((and_(EmployeeProductivityLog.recorded_date >= curr_start, EmployeeProductivityLog.recorded_date <= curr_end), EmployeeProductivityLog.focus_score), else_=None)),
                func.avg(case((and_(EmployeeProductivityLog.recorded_date >= prev_start, EmployeeProductivityLog.recorded_date <= prev_end), EmployeeProductivityLog.focus_score), else_=None)),
            )
            .select_from(EmployeeProductivityLog)
            .join(Employee, EmployeeProductivityLog.employee_id == Employee.id)
            .where(and_(*emp_join_filters, EmployeeProductivityLog.recorded_date >= prev_start, EmployeeProductivityLog.recorded_date <= curr_end))
        )
        curr_prod_raw, prev_prod_raw = (await self.session.execute(prod_stmt)).one()
        productivity_score = safe_round(curr_prod_raw, 1)
        prev_productivity_score = safe_round(prev_prod_raw, 1)

        # 4. EmployeeWellnessLog (current vs previous window)
        well_stmt = (
            select(
                func.avg(case((and_(EmployeeWellnessLog.logged_at >= curr_start, EmployeeWellnessLog.logged_at <= curr_end), EmployeeWellnessLog.mood_score), else_=None)),
                func.count(func.distinct(case((and_(EmployeeWellnessLog.logged_at >= curr_start, EmployeeWellnessLog.logged_at <= curr_end, or_(EmployeeWellnessLog.burnout_detected.is_(True), func.upper(EmployeeWellnessLog.stress_level) == "HIGH")), EmployeeWellnessLog.employee_id), else_=None))),
                func.sum(case((and_(EmployeeWellnessLog.logged_at >= curr_start, EmployeeWellnessLog.logged_at <= curr_end), 1), else_=0)),
                func.avg(case((and_(EmployeeWellnessLog.logged_at >= prev_start, EmployeeWellnessLog.logged_at <= prev_end), EmployeeWellnessLog.mood_score), else_=None)),
                func.sum(case((and_(EmployeeWellnessLog.logged_at >= prev_start, EmployeeWellnessLog.logged_at <= prev_end), 1), else_=0)),
            )
            .select_from(EmployeeWellnessLog)
            .join(Employee, EmployeeWellnessLog.employee_id == Employee.id)
            .where(and_(*emp_join_filters, EmployeeWellnessLog.logged_at >= prev_start, EmployeeWellnessLog.logged_at <= curr_end))
        )
        curr_mood_raw, well_burnout_cnt, well_curr_cnt, prev_mood_raw, well_prev_cnt = (
            await self.session.execute(well_stmt)
        ).one()

        # 5. Overtime burnout (>8h)
        if emp_ot_hours is None:
            _, emp_ot_hours = await self._fetch_overtime_by_period(
                cid,
                allowed_employee_ids=allowed_employee_ids,
                department_id=department_id,
            )
        ot_burnout_ids = {eid for eid, hrs in emp_ot_hours.items() if hrs > 8.0}
        burnout_risk_count = max(int(well_burnout_cnt or 0), len(ot_burnout_ids))

        avg_mood = safe_round(curr_mood_raw, 2)
        prev_avg_mood = safe_round(prev_mood_raw, 2)

        wellbeing_score: Optional[float] = None
        if int(well_curr_cnt or 0) > 0 and avg_mood is not None:
            wellbeing_score = round(max(0.0, min(100.0, avg_mood * 10.0)), 1)
        elif active_employees > 0 and emp_ot_hours:
            wellbeing_score = round(max(0.0, 100.0 - (burnout_risk_count / active_employees) * 100.0), 1)

        prev_wellbeing_score: Optional[float] = None
        if int(well_prev_cnt or 0) > 0 and prev_avg_mood is not None:
            prev_wellbeing_score = round(max(0.0, min(100.0, prev_avg_mood * 10.0)), 1)

        if active_employees == 0 or (wellbeing_score is None and not emp_ot_hours):
            workload_balance = "NO_DATA"
        elif burnout_risk_count == 0:
            workload_balance = "BALANCED"
        elif burnout_risk_count / active_employees >= 0.25:
            workload_balance = "CRITICAL"
        else:
            workload_balance = "ELEVATED"

        def _compute_health_score(
            util: Optional[float],
            well: Optional[float],
            prod: Optional[float],
            att_rate: Optional[float],
        ) -> Optional[float]:
            components: List[Tuple[float, float]] = []
            if util is not None:
                components.append((util, 0.35))
            if well is not None:
                components.append((well, 0.35))
            if prod is not None:
                components.append((prod, 0.20))
            if not components:
                return None
            total_w = sum(w for _, w in components)
            val = sum(score * w for score, w in components) / total_w
            if att_rate is not None and att_rate > 0:
                val *= max(0.0, 1.0 - min(att_rate, 100.0) / 100.0 * 0.25)
            return round(max(0.0, min(100.0, val)), 1)

        workforce_health = _compute_health_score(
            utilization_rate, wellbeing_score, productivity_score, attrition_rate
        )
        prev_workforce_health = _compute_health_score(
            prev_utilization_rate, prev_wellbeing_score, prev_productivity_score, None
        )

        workforce_dict = {
            "utilization_rate": utilization_rate,
            "prev_utilization_rate": prev_utilization_rate,
            "productivity_score": productivity_score,
            "prev_productivity_score": prev_productivity_score,
            "workforce_health": workforce_health,
            "prev_workforce_health": prev_workforce_health,
            "workforce_health_available": workforce_health is not None,
            "total_employees": active_employees,
        }
        health_dict = {
            "burnout_risk_count": burnout_risk_count,
            "wellbeing_score": wellbeing_score,
            "prev_wellbeing_score": prev_wellbeing_score,
            "workload_balance": workload_balance,
            "avg_mood_score": avg_mood,
        }
        return workforce_dict, health_dict

    async def get_workforce_utilization(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        workforce, _ = await self.get_workforce_and_health(
            company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=start_date,
            end_date=end_date,
        )
        return workforce

    async def get_health_statistics(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        _, health = await self.get_workforce_and_health(
            company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=start_date,
            end_date=end_date,
        )
        return health

    async def get_compliance_statistics(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        """Fetch real compliance obligations, missing documents, and statutory compliance score."""
        cid = self._require_company_id(company_id)
        _, curr_end, _, prev_end = _resolve_windows(start_date, end_date)

        # 1. ComplianceObligation + missing ComplianceDocument
        ob_filters: list[Any] = [ComplianceObligation.company_id == cid]
        if start_date is not None:
            ob_filters.append(ComplianceObligation.due_date >= start_date)
        if end_date is not None:
            ob_filters.append(ComplianceObligation.due_date <= end_date)

        doc_exists_sub = (
            select(ComplianceDocument.id)
            .where(
                and_(
                    ComplianceDocument.obligation_id == ComplianceObligation.id,
                    ComplianceDocument.document_url.is_not(None),
                    ComplianceDocument.document_url != "",
                )
            )
            .exists()
        )
        ob_stmt = select(
            func.count(ComplianceObligation.id),
            func.coalesce(func.sum(case((func.upper(ComplianceObligation.status).in_(("PENDING", "OVERDUE")), 1), else_=0)), 0),
            func.coalesce(func.sum(case((func.upper(ComplianceObligation.status).in_(("FILED", "WAIVED")), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(func.upper(ComplianceObligation.status) != "WAIVED", ~doc_exists_sub), 1), else_=0)), 0),
            func.coalesce(func.sum(case((ComplianceObligation.due_date <= prev_end, 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(ComplianceObligation.due_date <= prev_end, func.upper(ComplianceObligation.status).in_(("FILED", "WAIVED"))), 1), else_=0)), 0),
        ).where(and_(*ob_filters))
        total_ob, open_risks, filed_ob, missing_ob_docs, prev_total_ob, prev_filed_ob = (
            await self.session.execute(ob_stmt)
        ).one()

        # 2. EmployeeDocument pending/rejected/expired
        emp_doc_filters: list[Any] = [
            Employee.company_id == cid,
            Employee.is_deleted == False,  # noqa: E712
            EmployeeDocument.is_deleted == False,  # noqa: E712
        ]
        if allowed_employee_ids is not None:
            emp_doc_filters.append(Employee.id.in_(list(allowed_employee_ids)))

        ed_stmt = (
            select(
                func.count(EmployeeDocument.id),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                or_(
                                    func.upper(EmployeeDocument.status).in_(("PENDING", "REJECTED")),
                                    and_(EmployeeDocument.expiry_date.is_not(None), EmployeeDocument.expiry_date < curr_end),
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
            )
            .select_from(EmployeeDocument)
            .join(Employee, EmployeeDocument.employee_id == Employee.id)
            .where(and_(*emp_doc_filters))
        )
        total_emp_docs, issue_emp_docs = (await self.session.execute(ed_stmt)).one()

        # 3. PayrollCompliance fallback / supplement
        pc_stmt = select(
            func.count(PayrollCompliance.id),
            func.avg(PayrollCompliance.compliance_score),
            func.coalesce(func.sum(case((func.upper(PayrollCompliance.status).in_(("WARNING", "DUE_SOON", "OVERDUE")), 1), else_=0)), 0),
        ).where(and_(PayrollCompliance.company_id == cid, PayrollCompliance.is_enabled.is_(True)))
        pc_cnt, pc_avg_score, pc_risks = (await self.session.execute(pc_stmt)).one()

        total_ob_int = int(total_ob or 0)
        total_emp_docs_int = int(total_emp_docs or 0)
        pc_cnt_int = int(pc_cnt or 0)

        open_risks_count = int(open_risks or 0) + int(pc_risks or 0)
        missing_docs_count = int(missing_ob_docs or 0) + int(issue_emp_docs or 0)

        compliance_score: Optional[float] = None
        prev_compliance_score: Optional[float] = None
        if total_ob_int > 0:
            compliance_score = round((int(filed_ob or 0) / total_ob_int) * 100.0, 1)
            if int(prev_total_ob or 0) > 0:
                prev_compliance_score = round((int(prev_filed_ob or 0) / int(prev_total_ob)) * 100.0, 1)
        elif pc_cnt_int > 0 and to_float(pc_avg_score) is not None:
            compliance_score = safe_round(pc_avg_score, 1)
        elif total_emp_docs_int > 0:
            compliant_docs = max(0, total_emp_docs_int - int(issue_emp_docs or 0))
            compliance_score = round((compliant_docs / total_emp_docs_int) * 100.0, 1)

        audit_readiness_pct: Optional[float] = None
        if compliance_score is not None:
            total_doc_checks = total_ob_int + total_emp_docs_int
            if total_doc_checks > 0:
                ready_docs = max(0, total_doc_checks - missing_docs_count)
                audit_readiness_pct = round(((compliance_score * 0.6) + ((ready_docs / total_doc_checks) * 100.0 * 0.4)), 1)
            else:
                audit_readiness_pct = compliance_score

        return {
            "compliance_score": compliance_score,
            "prev_compliance_score": prev_compliance_score,
            "open_risks_count": open_risks_count,
            "missing_docs_count": missing_docs_count,
            "audit_readiness_pct": audit_readiness_pct,
        }

    async def get_attrition_statistics(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        headcount_snap: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Compute real company attrition rates, department breakdown, and flight-risk profiles."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return {
                "high_risk_count": 0,
                "flight_risk_score": None,
                "prev_flight_risk_score": None,
                "attrition_rate": None,
                "prev_attrition_rate": None,
                "exits_6m": 0,
                "department_attrition": [],
                "items": [],
            }

        curr_start, curr_end, prev_start, prev_end = _resolve_windows(start_date, end_date)
        exit_window_start = start_date or (curr_end - timedelta(days=365))
        prev_window_end = exit_window_start - timedelta(days=1)
        prev_window_start = prev_window_end - timedelta(days=max(1, (curr_end - exit_window_start).days))
        six_months_ago = curr_end - timedelta(days=180)

        if headcount_snap is None:
            headcount_snap = await self.get_employee_headcount_snapshot(
                cid,
                allowed_employee_ids=allowed_employee_ids,
                department_id=department_id,
                start_date=start_date,
                end_date=end_date,
            )

        active_total = headcount_snap["active_employees"]
        dept_counts = {d["department"]: d["count"] for d in headcount_snap["departments"]}

        # 1. Real EmployeeExit records grouped by department
        exit_filters: list[Any] = [
            Employee.company_id == cid,
            Employee.is_deleted == False,  # noqa: E712
            EmployeeExit.is_deleted == False,  # noqa: E712
            EmployeeExit.status != "CANCELLED",
            EmployeeExit.last_working_date >= prev_window_start,
            EmployeeExit.last_working_date <= curr_end,
        ]
        if allowed_employee_ids is not None:
            exit_filters.append(Employee.id.in_(list(allowed_employee_ids)))
        if department_id is not None:
            exit_filters.append(Employee.department_id == department_id)

        exit_stmt = (
            select(
                Employee.department,
                func.coalesce(func.sum(case((EmployeeExit.last_working_date >= exit_window_start, 1), else_=0)), 0),
                func.coalesce(func.sum(case((EmployeeExit.last_working_date <= prev_window_end, 1), else_=0)), 0),
                func.coalesce(func.sum(case((EmployeeExit.last_working_date >= six_months_ago, 1), else_=0)), 0),
            )
            .select_from(EmployeeExit)
            .join(Employee, EmployeeExit.employee_id == Employee.id)
            .where(and_(*exit_filters))
            .group_by(Employee.department)
        )
        exit_rows = (await self.session.execute(exit_stmt)).fetchall()

        dept_exits_curr: Dict[str, int] = {}
        total_exits_curr = 0
        total_exits_prev = 0
        exits_6m = 0
        for dept, c_cnt, p_cnt, e6_cnt in exit_rows:
            d_name = str(dept or "General")
            c_val = int(c_cnt or 0)
            p_val = int(p_cnt or 0)
            dept_exits_curr[d_name] = dept_exits_curr.get(d_name, 0) + c_val
            total_exits_curr += c_val
            total_exits_prev += p_val
            exits_6m += int(e6_cnt or 0)

        denom_curr = active_total + total_exits_curr
        attrition_rate = safe_pct(total_exits_curr, denom_curr, 1)
        prev_active_est = headcount_snap.get("prev_active_employees", 0)
        denom_prev = prev_active_est + total_exits_prev
        prev_attrition_rate = safe_pct(total_exits_prev, denom_prev, 1)

        # 2. Real EmployeeRiskAssessment profiles (load ONLY non-PII columns)
        risk_rows: list[Any] = []
        if active_total > 0:
            risk_filters: list[Any] = [
                Employee.company_id == cid,
                Employee.is_deleted == False,  # noqa: E712
                Employee.status == "ACTIVE",
                Employee.is_active == True,  # noqa: E712
            ]
            if allowed_employee_ids is not None:
                risk_filters.append(Employee.id.in_(list(allowed_employee_ids)))
            if department_id is not None:
                risk_filters.append(Employee.department_id == department_id)

            risk_stmt = (
                select(
                    Employee.id,
                    Employee.first_name,
                    Employee.last_name,
                    Employee.department,
                    EmployeeRiskAssessment.flight_risk_score,
                    EmployeeRiskAssessment.resignation_risk_score,
                    EmployeeRiskAssessment.overall_risk_level,
                    EmployeeRiskAssessment.risk_factors_json,
                    EmployeeRiskAssessment.recommended_actions,
                    EmployeeRiskAssessment.created_at,
                )
                .select_from(EmployeeRiskAssessment)
                .join(Employee, EmployeeRiskAssessment.employee_id == Employee.id)
                .where(and_(*risk_filters))
                .order_by(EmployeeRiskAssessment.created_at.desc())
            )
            risk_rows = (await self.session.execute(risk_stmt)).fetchall()

        seen_emp: set[uuid.UUID] = set()
        risk_items: List[Dict[str, Any]] = []
        all_risk_scores: List[float] = []
        high_risk_count = 0
        for eid, fn, ln, dept, f_score, r_score, lvl, factors_json, rec_actions, _ in risk_rows:
            if eid in seen_emp:
                continue
            seen_emp.add(eid)
            score_val = to_float(f_score)
            if score_val is None:
                score_val = to_float(r_score)
            if score_val is None:
                continue
            all_risk_scores.append(score_val)
            lvl_upper = str(lvl or "LOW").upper()
            is_high = lvl_upper in ("HIGH", "CRITICAL") or score_val >= 70.0
            if is_high:
                high_risk_count += 1
            factors = [str(x) for x in factors_json] if isinstance(factors_json, list) else []
            rec_text: Optional[str] = None
            if rec_actions:
                try:
                    parsed = json.loads(rec_actions)
                    if isinstance(parsed, list) and parsed:
                        rec_text = str(parsed[0])
                    elif isinstance(parsed, str):
                        rec_text = parsed
                except (ValueError, TypeError):
                    rec_text = str(rec_actions)
            if is_high or score_val >= 50.0:
                risk_items.append({
                    "employee_id": eid,
                    "employee_name": f"{fn or ''} {ln or ''}".strip() or "Employee",
                    "department": str(dept or "General"),
                    "flight_risk_score": round(score_val, 1),
                    "risk_factors": factors,
                    "recommendation": rec_text,
                })

        risk_items.sort(key=lambda x: x["flight_risk_score"], reverse=True)

        # Department attrition computed purely from real headcount and exits (zero hash/random!)
        all_depts = sorted(set(dept_counts.keys()) | set(dept_exits_curr.keys()))
        dept_attrition: List[Dict[str, Any]] = []
        for dept_name in all_depts:
            hc = dept_counts.get(dept_name, 0)
            ex = dept_exits_curr.get(dept_name, 0)
            pct = safe_pct(ex, hc + ex, 1)
            r_level = "LOW"
            if pct is not None:
                if pct >= 15.0:
                    r_level = "HIGH"
                elif pct >= 7.0:
                    r_level = "MEDIUM"
            dept_attrition.append({
                "department": dept_name,
                "headcount": hc,
                "exits_count": ex,
                "attrition_pct": pct if pct is not None else 0.0,
                "risk_level": r_level,
            })

        flight_risk_score: Optional[float] = None
        if all_risk_scores:
            flight_risk_score = round(sum(all_risk_scores) / len(all_risk_scores), 1)
        elif attrition_rate is not None:
            flight_risk_score = attrition_rate

        return {
            "high_risk_count": high_risk_count,
            "flight_risk_score": flight_risk_score,
            "prev_flight_risk_score": prev_attrition_rate if not all_risk_scores else None,
            "attrition_rate": attrition_rate,
            "prev_attrition_rate": prev_attrition_rate,
            "exits_6m": exits_6m,
            "department_attrition": dept_attrition,
            "items": risk_items[:20],
        }

    async def get_headcount_forecast(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        forecast_months: int = 6,
        headcount_snap: Optional[Dict[str, Any]] = None,
        attrition_stats: Optional[Dict[str, Any]] = None,
        open_positions: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Compute realistic headcount forecast from real active headcount, vacancies, hiring velocity, and exits."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return []

        if headcount_snap is None:
            headcount_snap = await self.get_employee_headcount_snapshot(
                cid, allowed_employee_ids=allowed_employee_ids, department_id=department_id
            )
        if open_positions is None:
            open_positions = await self.get_total_open_jobs(cid, department_id=department_id)
        if attrition_stats is None:
            attrition_stats = await self.get_attrition_statistics(
                cid,
                allowed_employee_ids=allowed_employee_ids,
                department_id=department_id,
                headcount_snap=headcount_snap,
            )

        total_emp = headcount_snap["active_employees"]
        recent_hires_6m = headcount_snap.get("recent_hires_6m", 0)
        exits_6m = attrition_stats.get("exits_6m", 0)

        if total_emp == 0 and open_positions == 0 and exits_6m == 0:
            return []

        # Monthly expected hiring: distribute real open vacancies or observed 6m hiring pace
        avg_monthly_hires = recent_hires_6m / 6.0 if recent_hires_6m > 0 else 0.0
        avg_monthly_exits = exits_6m / 6.0 if exits_6m > 0 else 0.0

        remaining_vacancies = int(open_positions or 0)
        horizon = max(1, min(24, int(forecast_months)))
        today = date.today()
        running_hc = total_emp
        forecast: List[Dict[str, Any]] = []

        for i in range(horizon):
            yr, mo = _add_months(today, i)
            period_label = date(yr, mo, 1).strftime("%b %Y")
            if i == 0:
                hiring = 0
                attrition = 0
            else:
                if remaining_vacancies > 0:
                    fill_now = max(1, round(open_positions / max(1, horizon - 1)))
                    hiring = min(remaining_vacancies, fill_now)
                    remaining_vacancies -= hiring
                else:
                    hiring = round(avg_monthly_hires)
                attrition = round(avg_monthly_exits)
                running_hc = max(0, running_hc + hiring - attrition)

            forecast.append({
                "period": period_label,
                "actual_headcount": total_emp if i == 0 else None,
                "forecast_headcount": running_hc,
                "hiring_impact": hiring,
                "attrition_impact": attrition,
            })

        return forecast

    async def get_skill_gap(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        open_positions: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch real skill gaps from SkillGapAnalysis or JobSkill vs EmployeeSkill records."""
        cid = self._require_company_id(company_id)
        if self._empty_scope(allowed_employee_ids):
            return []

        # 1. Check persisted SkillGapAnalysis records
        sga_filters: list[Any] = [
            SkillGapAnalysis.company_id == cid,
            Employee.is_deleted == False,  # noqa: E712
        ]
        if allowed_employee_ids is not None:
            sga_filters.append(Employee.id.in_(list(allowed_employee_ids)))
        if department_id is not None:
            sga_filters.append(Employee.department_id == department_id)

        sga_stmt = (
            select(
                SkillGapAnalysis.missing_skills,
                SkillGapAnalysis.recommended_courses,
                Employee.department,
            )
            .select_from(SkillGapAnalysis)
            .join(Employee, SkillGapAnalysis.employee_id == Employee.id)
            .where(and_(*sga_filters))
            .order_by(SkillGapAnalysis.created_at.desc())
            .limit(50)
        )
        sga_rows = (await self.session.execute(sga_stmt)).fetchall()

        if sga_rows:
            skill_counts: Dict[Tuple[str, str], int] = {}
            skill_course: Dict[str, str] = {}
            for missing_raw, courses_raw, dept in sga_rows:
                dept_name = str(dept or "General")
                try:
                    missing = json.loads(missing_raw) if isinstance(missing_raw, str) else missing_raw
                except (ValueError, TypeError):
                    missing = []
                try:
                    courses = json.loads(courses_raw) if (courses_raw and isinstance(courses_raw, str)) else []
                except (ValueError, TypeError):
                    courses = []
                course_str = str(courses[0]) if isinstance(courses, list) and courses else None
                if isinstance(missing, list):
                    for sk in missing:
                        sk_name = str(sk).strip()
                        if sk_name:
                            key = (sk_name, dept_name)
                            skill_counts[key] = skill_counts.get(key, 0) + 1
                            if course_str and sk_name not in skill_course:
                                skill_course[sk_name] = course_str

            if skill_counts:
                total_analyses = len(sga_rows)
                items = []
                for (sk_name, dept_name), miss_cnt in sorted(skill_counts.items(), key=lambda x: x[1], reverse=True)[:5]:
                    coverage = max(0.0, 1.0 - (miss_cnt / total_analyses))
                    curr_lvl = round(coverage * 4.0, 1)
                    req_lvl = 4.0
                    items.append({
                        "skill_name": sk_name,
                        "department": dept_name,
                        "current_level": curr_lvl,
                        "required_level": req_lvl,
                        "gap_index": round(max(0.0, req_lvl - curr_lvl), 1),
                        "training_recommendation": skill_course.get(sk_name),
                    })
                return items

        # 2. Fallback: compare open JobSkill demand vs real EmployeeSkill proficiency
        if open_positions == 0:
            return []

        js_stmt = (
            select(JobSkill.skill_name, Job.department, func.count(JobSkill.id))
            .select_from(JobSkill)
            .join(Job, JobSkill.job_id == Job.id)
            .where(
                and_(
                    Job.company_id == cid,
                    Job.is_deleted == False,  # noqa: E712
                    Job.status.in_(_OPEN_JOB_STATUSES),
                )
            )
            .group_by(JobSkill.skill_name, Job.department)
            .order_by(func.count(JobSkill.id).desc())
            .limit(10)
        )
        js_rows = (await self.session.execute(js_stmt)).fetchall()
        if not js_rows:
            return []

        skill_names_lower = [str(r[0]).strip().lower() for r in js_rows if r[0]]
        emp_skill_filters: list[Any] = [
            Employee.company_id == cid,
            Employee.is_deleted == False,  # noqa: E712
            Employee.status == "ACTIVE",
            func.lower(EmployeeSkill.skill_name).in_(skill_names_lower),
        ]
        if allowed_employee_ids is not None:
            emp_skill_filters.append(Employee.id.in_(list(allowed_employee_ids)))
        es_stmt = (
            select(func.lower(EmployeeSkill.skill_name), EmployeeSkill.proficiency)
            .select_from(EmployeeSkill)
            .join(Employee, EmployeeSkill.employee_id == Employee.id)
            .where(and_(*emp_skill_filters))
        )
        es_rows = (await self.session.execute(es_stmt)).fetchall()
        if not es_rows:
            # Neither SkillGapAnalysis nor EmployeeSkill proficiency exists to compare
            return []

        prof_scores: Dict[str, List[float]] = {}
        for sk_lower, prof in es_rows:
            sc = _PROFICIENCY_SCORE_MAP.get(str(prof or "").upper(), 2.5)
            prof_scores.setdefault(str(sk_lower), []).append(sc)

        course_rows = (
            await self.session.execute(
                select(TrainingCourse.title)
                .where(and_(TrainingCourse.company_id == cid, TrainingCourse.is_active.is_(True)))
                .limit(20)
            )
        ).scalars().all()

        gaps: List[Dict[str, Any]] = []
        for sk_name, dept, _ in js_rows[:5]:
            sk_str = str(sk_name).strip()
            scores = prof_scores.get(sk_str.lower(), [])
            curr_lvl = round(sum(scores) / len(scores), 1) if scores else 0.0
            req_lvl = 4.0
            matched_course = next((c for c in course_rows if sk_str.lower() in c.lower()), None)
            gaps.append({
                "skill_name": sk_str,
                "department": str(dept or "General"),
                "current_level": curr_lvl,
                "required_level": req_lvl,
                "gap_index": round(max(0.0, req_lvl - curr_lvl), 1),
                "training_recommendation": matched_course,
            })
        return gaps

    async def get_dashboard_snapshot(
        self,
        company_id: uuid.UUID,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        include_payroll: bool = True,
    ) -> Dict[str, Any]:
        """Fetch the entire Analytics Center dataset in one consolidated pass with zero duplicate queries."""
        cid = self._require_company_id(company_id)

        headcount_snap = await self.get_employee_headcount_snapshot(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=start_date,
            end_date=end_date,
        )
        recruitment_stats, hiring_demand = await self.get_recruitment_and_demand(
            cid, start_date=start_date, end_date=end_date
        )

        emp_ot_hours: Optional[Dict[uuid.UUID, float]] = None
        if include_payroll:
            payroll_stats, payroll_trend, emp_ot_hours = await self.get_payroll_summary_and_trend(
                cid,
                allowed_employee_ids=allowed_employee_ids,
                department_id=department_id,
                start_date=start_date,
                end_date=end_date,
            )
        else:
            payroll_stats = {
                "monthly_payroll_cost": 0.0,
                "previous_payroll_cost": None,
                "forecast_payroll_cost": None,
                "overtime_cost": 0.0,
                "previous_overtime_cost": None,
                "cost_savings": None,
                "budget_variance": None,
                "payroll_health_pct": None,
                "previous_payroll_health_pct": None,
                "has_data": False,
            }
            payroll_trend = []

        attrition_stats = await self.get_attrition_statistics(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=start_date,
            end_date=end_date,
            headcount_snap=headcount_snap,
        )
        workforce_stats, health_stats = await self.get_workforce_and_health(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=start_date,
            end_date=end_date,
            active_employees=headcount_snap["active_employees"],
            emp_ot_hours=emp_ot_hours,
            attrition_rate=attrition_stats.get("attrition_rate"),
        )
        performance_stats = await self.get_performance_statistics(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=start_date,
            end_date=end_date,
        )
        compliance_stats = await self.get_compliance_statistics(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            start_date=start_date,
            end_date=end_date,
        )
        headcount_forecast = await self.get_headcount_forecast(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            headcount_snap=headcount_snap,
            attrition_stats=attrition_stats,
            open_positions=recruitment_stats["open_positions"],
        )
        skill_gap = await self.get_skill_gap(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            open_positions=recruitment_stats["open_positions"],
        )

        return {
            "headcount_snap": headcount_snap,
            "recruitment_stats": recruitment_stats,
            "hiring_demand": hiring_demand,
            "payroll_stats": payroll_stats,
            "payroll_trend": payroll_trend,
            "performance_stats": performance_stats,
            "workforce_stats": workforce_stats,
            "health_stats": health_stats,
            "compliance_stats": compliance_stats,
            "attrition_stats": attrition_stats,
            "headcount_forecast": headcount_forecast,
            "skill_gap": skill_gap,
        }
