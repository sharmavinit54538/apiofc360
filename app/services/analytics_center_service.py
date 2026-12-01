"""Business logic layer for AI Analytics Center module APIs."""

from __future__ import annotations

import logging
import re
import uuid
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ForbiddenException
from app.repositories.analytics_center_repository import (
    AnalyticsCenterRepository,
    safe_pct,
    safe_round,
    to_float,
)
from app.schemas.analytics_center import (
    AnalyticsDashboardData,
    AnalyticsGeneratePayload,
    AnalyticsKPIItem,
    AnalyticsKPIsResponse,
    AnalyticsPredictPayload,
    AttritionPredictionResponse,
    AttritionRiskItem,
    ComplianceAnalyticsResponse,
    ExecutiveSummaryData,
    ExecutiveSummaryResponse,
    HeadcountForecastItem,
    HeadcountForecastResponse,
    HealthAnalyticsResponse,
    HiringDemandItem,
    HiringDemandResponse,
    PayrollTrendItem,
    PayrollTrendResponse,
    PerformanceAnalyticsResponse,
    RecruitmentAnalyticsResponse,
    SkillGapItem,
    SkillGapResponse,
    WorkforceAnalyticsResponse,
)

logger = logging.getLogger(__name__)

_PRESET_DAYS = {
    "7d": 7,
    "1w": 7,
    "week": 7,
    "last_7_days": 7,
    "30d": 30,
    "1m": 30,
    "month": 30,
    "last_30_days": 30,
    "90d": 90,
    "3m": 90,
    "quarter": 90,
    "last_90_days": 90,
    "6m": 180,
    "last_6_months": 180,
    "12m": 365,
    "1y": 365,
    "year": 365,
    "last_12_months": 365,
}
_ISO_PAIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*(?:to|:|\.\.|,)\s*(\d{4}-\d{2}-\d{2})$", re.IGNORECASE)


def validate_and_resolve_date_range(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    date_range: Optional[str] = None,
) -> Tuple[Optional[date], Optional[date]]:
    """Validate optional date filters and parse date_range presets/pairs; raise HTTP 422 on invalid input."""
    if start_date is not None and end_date is not None and start_date > end_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="start_date must be earlier than or equal to end_date.",
        )

    if date_range is not None:
        raw = str(date_range).strip().lower()
        if not raw:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="date_range cannot be blank when provided.",
            )
        today = date.today()
        if raw in _PRESET_DAYS:
            parsed_end = today
            parsed_start = today - timedelta(days=_PRESET_DAYS[raw] - 1)
        elif raw in {"mtd", "this_month"}:
            parsed_end = today
            parsed_start = today.replace(day=1)
        elif raw == "this_quarter":
            parsed_end = today
            q_month = ((today.month - 1) // 3) * 3 + 1
            parsed_start = date(today.year, q_month, 1)
        elif raw in {"ytd", "this_year"}:
            parsed_end = today
            parsed_start = date(today.year, 1, 1)
        else:
            match = _ISO_PAIR_RE.match(raw)
            if not match:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Invalid date_range format. Use 7d, 30d, 90d, 6m, 12m, mtd, ytd, or YYYY-MM-DD:YYYY-MM-DD.",
                )
            try:
                parsed_start = date.fromisoformat(match.group(1))
                parsed_end = date.fromisoformat(match.group(2))
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Invalid calendar date in date_range.",
                ) from exc
            if parsed_start > parsed_end:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="date_range start date must be earlier than or equal to end date.",
                )

        if start_date is None:
            start_date = parsed_start
        if end_date is None:
            end_date = parsed_end
        if start_date > end_date:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="start_date must be earlier than or equal to end_date.",
            )

    return start_date, end_date


def _compute_trend(
    current: Any,
    previous: Any,
    *,
    is_percentage: bool = True,
) -> Tuple[Optional[str], str]:
    """Compute real trend indicator and formatted change string without hardcoding."""
    curr = to_float(current)
    prev = to_float(previous)
    if curr is None or prev is None:
        return None, "NO_DATA"

    if is_percentage:
        delta = round(curr - prev, 1)
        if abs(delta) < 0.05:
            return "0.0%", "STABLE"
        return f"{delta:+.1f}%", ("UP" if delta > 0 else "DOWN")

    delta_int = int(round(curr - prev))
    if delta_int == 0:
        return "0", "STABLE"
    return f"{delta_int:+d}", ("UP" if delta_int > 0 else "DOWN")


class AnalyticsCenterService:
    """Service handling multi-module HRMS data aggregation and honest analytics reporting."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = AnalyticsCenterRepository(session)

    @staticmethod
    def _require_company(company_id: Optional[uuid.UUID]) -> uuid.UUID:
        if company_id is None:
            raise ForbiddenException(message="Organization context (company_id) is required.")
        return company_id

    @staticmethod
    def _build_executive_summary(
        *,
        total_emp: int,
        open_jobs: int,
        workforce_stats: Dict[str, Any],
        health_stats: Dict[str, Any],
        compliance_stats: Dict[str, Any],
        attrition_stats: Dict[str, Any],
        payroll_stats: Dict[str, Any],
        recruitment_stats: Dict[str, Any],
        performance_stats: Dict[str, Any],
        include_payroll: bool,
    ) -> ExecutiveSummaryData:
        """Build data-driven executive summary without fabricated numbers or dummy recommendations."""
        wf_health = safe_round(workforce_stats.get("workforce_health"), 1)
        attrition_score = safe_round(attrition_stats.get("flight_risk_score"), 1)
        high_risk = int(attrition_stats.get("high_risk_count") or 0)
        burnout_cnt = int(health_stats.get("burnout_risk_count") or 0)
        open_risks = int(compliance_stats.get("open_risks_count") or 0)
        missing_docs = int(compliance_stats.get("missing_docs_count") or 0)
        comp_score = safe_round(compliance_stats.get("compliance_score"), 1)

        has_any_data = any([
            total_emp > 0,
            open_jobs > 0,
            bool(payroll_stats.get("has_data")),
            comp_score is not None,
            int(recruitment_stats.get("total_applications") or 0) > 0,
            int(performance_stats.get("completed_reviews") or 0) > 0,
        ])

        if not has_any_data:
            msg = (
                "No workforce, recruitment, payroll, or compliance data is available yet for this company. "
                "Add employees or complete operational cycles to generate live analytics."
            )
            return ExecutiveSummaryData(
                totalInsights=0,
                total_insights=0,
                executiveSummary=msg,
                executive_summary=msg,
                recommendations=[],
                keyInsights=[],
                risks=[],
                opportunities=[],
            )

        key_insights: List[str] = []
        risks: List[str] = []
        opportunities: List[str] = []
        recommendations: List[str] = []

        if total_emp > 0:
            key_insights.append(f"Active workforce stands at {total_emp} employee(s).")
        if wf_health is not None:
            key_insights.append(f"Workforce health index is {wf_health:.1f}% based on recorded attendance, wellbeing, and productivity signals.")
        if open_jobs > 0:
            apps = int(recruitment_stats.get("total_applications") or 0)
            key_insights.append(f"{open_jobs} open position(s) active with {apps} recorded application(s).")
        if include_payroll and payroll_stats.get("has_data"):
            m_cost = to_float(payroll_stats.get("monthly_payroll_cost")) or 0.0
            ot_cost = to_float(payroll_stats.get("overtime_cost")) or 0.0
            key_insights.append(f"Latest payroll cycle recorded {m_cost:,.2f} gross earnings and {ot_cost:,.2f} overtime cost.")

        if high_risk > 0:
            risks.append(f"{high_risk} employee(s) currently flagged at high attrition risk.")
            recommendations.append("Prioritize retention check-ins for employees flagged with elevated flight-risk scores.")
        if burnout_cnt > 0:
            risks.append(f"{burnout_cnt} employee(s) show elevated burnout or high-stress/overtime indicators.")
            recommendations.append("Rebalance workload distribution and review overtime allocations for affected employees.")
        if open_risks > 0 or missing_docs > 0:
            risks.append(f"Compliance tracker shows {open_risks} pending/overdue obligation(s) and {missing_docs} missing/expired document(s).")
            recommendations.append("Resolve pending statutory compliance filings and verify outstanding employee documents.")

        if int(performance_stats.get("top_performers_count") or 0) > 0:
            top_cnt = int(performance_stats["top_performers_count"])
            opportunities.append(f"{top_cnt} top performer(s) rated 4.0+ identified in performance reviews.")
        if open_jobs > 0 and int(recruitment_stats.get("total_applications") or 0) > 0:
            opportunities.append("Active candidate pipeline available to convert open requisitions.")
        if comp_score is not None and comp_score >= 90.0 and open_risks == 0:
            opportunities.append(f"Strong compliance posture maintained at {comp_score:.1f}%.")

        total_insights = len(key_insights) + len(risks) + len(opportunities) + len(recommendations)
        health_fragment = f"workforce health is {wf_health:.1f}%" if wf_health is not None else "workforce health metrics are pending operational logs"
        attrition_fragment = f"attrition risk is {attrition_score:.1f}%" if attrition_score is not None else "attrition baseline is insufficient"
        summary_md = (
            f"### Executive Workforce Summary\n\n"
            f"Organization currently tracks **{total_emp} active employee(s)** and **{open_jobs} open position(s)**; "
            f"{health_fragment}, and {attrition_fragment}."
        )
        summary_plain = (
            f"Organization tracks {total_emp} active employee(s) and {open_jobs} open position(s); "
            f"{health_fragment}, and {attrition_fragment}."
        )

        return ExecutiveSummaryData(
            totalInsights=total_insights,
            total_insights=total_insights,
            executiveSummary=summary_md,
            executive_summary=summary_plain,
            recommendations=recommendations,
            keyInsights=key_insights,
            risks=risks,
            opportunities=opportunities,
        )

    async def _build_dashboard_with_snapshot(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        date_range: Optional[str] = None,
        include_payroll: bool = True,
    ) -> Tuple[AnalyticsDashboardData, Dict[str, Any]]:
        """Assemble full AI Insights Dashboard payload using real PostgreSQL data with zero duplicate queries."""
        cid = self._require_company(company_id)
        resolved_start, resolved_end = validate_and_resolve_date_range(start_date, end_date, date_range)

        snap = await self.repo.get_dashboard_snapshot(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=resolved_start,
            end_date=resolved_end,
            include_payroll=include_payroll,
        )

        headcount_snap = snap["headcount_snap"]
        total_emp = int(headcount_snap["active_employees"])
        prev_emp = int(headcount_snap["prev_active_employees"])
        recruitment_stats = snap["recruitment_stats"]
        open_jobs = int(recruitment_stats["open_positions"])
        payroll_stats = snap["payroll_stats"]
        performance_stats = snap["performance_stats"]
        health_stats = snap["health_stats"]
        compliance_stats = snap["compliance_stats"]
        attrition_stats = snap["attrition_stats"]
        workforce_stats = snap["workforce_stats"]
        headcount_forecast_data = snap["headcount_forecast"]
        hiring_demand_data = snap["hiring_demand"]
        payroll_trend_data = snap["payroll_trend"]
        skill_gap_data = snap["skill_gap"]

        summary = self._build_executive_summary(
            total_emp=total_emp,
            open_jobs=open_jobs,
            workforce_stats=workforce_stats,
            health_stats=health_stats,
            compliance_stats=compliance_stats,
            attrition_stats=attrition_stats,
            payroll_stats=payroll_stats,
            recruitment_stats=recruitment_stats,
            performance_stats=performance_stats,
            include_payroll=include_payroll,
        )

        wf_health = safe_round(workforce_stats.get("workforce_health"), 1)
        prev_wf_health = safe_round(workforce_stats.get("prev_workforce_health"), 1)
        wf_change, wf_trend = _compute_trend(wf_health, prev_wf_health, is_percentage=True)

        attrition_val = safe_round(attrition_stats.get("flight_risk_score"), 1)
        prev_attrition_val = safe_round(attrition_stats.get("prev_flight_risk_score"), 1)
        att_change, att_trend = _compute_trend(attrition_val, prev_attrition_val, is_percentage=True)

        payroll_health = safe_round(payroll_stats.get("payroll_health_pct"), 1) if include_payroll else None
        prev_payroll_health = safe_round(payroll_stats.get("previous_payroll_health_pct"), 1) if include_payroll else None
        pay_change, pay_trend = _compute_trend(payroll_health, prev_payroll_health, is_percentage=True)

        comp_score = safe_round(compliance_stats.get("compliance_score"), 1)
        prev_comp_score = safe_round(compliance_stats.get("prev_compliance_score"), 1)
        comp_change, comp_trend = _compute_trend(comp_score, prev_comp_score, is_percentage=True)

        emp_change, emp_trend = _compute_trend(total_emp, prev_emp if (total_emp > 0 or prev_emp > 0) else None, is_percentage=False)

        kpi_items = [
            {
                "key": "total_ai_insights",
                "label": "Total AI Insights",
                "value": summary.totalInsights,
                "change": None,
                "trend": "STABLE" if summary.totalInsights > 0 else "NO_DATA",
                "category": "Insights",
                "available": summary.totalInsights > 0,
            },
            {
                "key": "workforce_health",
                "label": "Workforce Health Score",
                "value": wf_health,
                "change": wf_change,
                "trend": wf_trend,
                "category": "Workforce",
                "available": wf_health is not None,
            },
            {
                "key": "attrition_risk",
                "label": "Attrition Risk %",
                "value": attrition_val,
                "change": att_change,
                "trend": att_trend,
                "category": "Retention",
                "available": attrition_val is not None,
            },
            {
                "key": "hiring_efficiency",
                "label": "Hiring Efficiency",
                "value": recruitment_stats.get("time_to_hire"),
                "change": None,
                "trend": "STABLE" if recruitment_stats.get("time_to_hire") is not None else "NO_DATA",
                "category": "Hiring",
                "available": recruitment_stats.get("time_to_hire") is not None,
            },
            {
                "key": "payroll_health",
                "label": "Payroll Health %",
                "value": payroll_health,
                "change": pay_change,
                "trend": pay_trend,
                "category": "Payroll",
                "available": payroll_health is not None,
            },
            {
                "key": "compliance_score",
                "label": "Compliance Score",
                "value": comp_score,
                "change": comp_change,
                "trend": comp_trend,
                "category": "Compliance",
                "available": comp_score is not None,
            },
            {
                "key": "active_employees",
                "label": "Active Employees",
                "value": total_emp,
                "change": emp_change,
                "trend": emp_trend,
                "category": "Workforce",
                "available": True,
            },
            {
                "key": "open_positions",
                "label": "Open Vacancies",
                "value": open_jobs,
                "change": None,
                "trend": "STABLE" if open_jobs > 0 else "NO_DATA",
                "category": "Hiring",
                "available": True,
            },
        ]

        headcount_forecast = [HeadcountForecastItem(**item) for item in headcount_forecast_data]
        hiring_demand = [HiringDemandItem(**item) for item in hiring_demand_data]
        payroll_trend = [PayrollTrendItem(**item) for item in payroll_trend_data]
        skill_gap = [SkillGapItem(**item) for item in skill_gap_data]

        recruitment_dict = {
            "pipelineHealth": recruitment_stats.get("pipeline_health", "NO_DATA"),
            "offerAcceptanceRate": recruitment_stats.get("offer_acceptance_rate"),
            "timeToHire": recruitment_stats.get("time_to_hire"),
            "candidateQualityScore": recruitment_stats.get("candidate_quality_score"),
            "openPositions": open_jobs,
            "totalApplications": recruitment_stats.get("total_applications", 0),
            "sources": recruitment_stats.get("sources", []),
        }

        performance_dict = {
            "topPerformersCount": performance_stats.get("top_performers_count", 0),
            "lowPerformersCount": performance_stats.get("low_performers_count", 0),
            "kpiAchievementPct": performance_stats.get("kpi_achievement_pct"),
            "promotionReadinessPct": performance_stats.get("promotion_readiness_pct"),
            "avgRating": performance_stats.get("avg_rating"),
            "activeGoals": performance_stats.get("active_goals", 0),
            "completedReviews": performance_stats.get("completed_reviews", 0),
            "items": performance_stats.get("items", []),
        }

        health_dict = {
            "burnoutRiskCount": health_stats.get("burnout_risk_count", 0),
            "wellbeingScore": health_stats.get("wellbeing_score"),
            "workloadBalance": health_stats.get("workload_balance", "NO_DATA"),
        }

        compliance_dict = {
            "complianceScore": compliance_stats.get("compliance_score"),
            "openRisksCount": compliance_stats.get("open_risks_count", 0),
            "missingDocsCount": compliance_stats.get("missing_docs_count", 0),
            "auditReadinessPct": compliance_stats.get("audit_readiness_pct"),
        }

        attrition_dict = {
            "highRiskCount": attrition_stats.get("high_risk_count", 0),
            "flightRiskScore": attrition_stats.get("flight_risk_score"),
            "attritionRate": attrition_stats.get("attrition_rate"),
            "departmentAttrition": attrition_stats.get("department_attrition", []),
        }

        risk_items = attrition_stats.get("items", [])
        high_cnt = sum(1 for item in risk_items if item["flight_risk_score"] >= 70.0)
        med_cnt = sum(1 for item in risk_items if 40.0 <= item["flight_risk_score"] < 70.0)
        low_cnt = max(0, total_emp - high_cnt - med_cnt) if total_emp > 0 else 0
        attrition_chart_data = (
            [
                {"label": "Low Risk", "value": low_cnt},
                {"label": "Medium Risk", "value": med_cnt},
                {"label": "High Risk", "value": high_cnt},
            ]
            if total_emp > 0
            else []
        )

        charts_dict = {
            "headcountChart": {
                "type": "line",
                "series": ["Actual", "AI Forecast"],
                "data": [item.model_dump() for item in headcount_forecast],
            },
            "payrollChart": {
                "type": "bar",
                "series": ["Base Payroll", "Overtime"],
                "data": [item.model_dump() for item in payroll_trend] if include_payroll else [],
            },
            "attritionChart": {
                "type": "donut",
                "series": ["Low Risk", "Medium Risk", "High Risk"],
                "data": attrition_chart_data,
            },
        }

        has_data = summary.totalInsights > 0 or total_emp > 0 or open_jobs > 0 or bool(payroll_stats.get("has_data"))

        dash = AnalyticsDashboardData(
            has_data=has_data,
            hasData=has_data,
            kpis=kpi_items,
            summary=summary,
            headcountForecast=headcount_forecast,
            headcount_forecast=headcount_forecast,
            hiringDemand=hiring_demand,
            hiring_demand=hiring_demand,
            payrollTrend=payroll_trend,
            payroll_trend=payroll_trend,
            skillGap=skill_gap,
            skill_gap=skill_gap,
            recruitment=recruitment_dict,
            performance=performance_dict,
            employeeHealth=health_dict,
            employee_health=health_dict,
            compliance=compliance_dict,
            attrition=attrition_dict,
            charts=charts_dict,
        )
        return dash, snap

    async def get_dashboard(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        date_range: Optional[str] = None,
        include_payroll: bool = True,
    ) -> AnalyticsDashboardData:
        """Assemble full AI Insights Dashboard payload using real PostgreSQL data with zero duplicate queries."""
        dash, _ = await self._build_dashboard_with_snapshot(
            company_id=company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=start_date,
            end_date=end_date,
            date_range=date_range,
            include_payroll=include_payroll,
        )
        return dash

    async def get_kpis(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        date_range: Optional[str] = None,
        include_payroll: bool = True,
    ) -> AnalyticsKPIsResponse:
        """Fetch real KPI metrics summary using the consolidated snapshot without duplicate queries."""
        dash, snap = await self._build_dashboard_with_snapshot(
            company_id=company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=start_date,
            end_date=end_date,
            date_range=date_range,
            include_payroll=include_payroll,
        )
        kpi_map = {item["key"]: item for item in dash.kpis}
        wf = snap["workforce_stats"]
        health = snap["health_stats"]

        avg_mood = to_float(health.get("avg_mood_score"))
        satisfaction_5pt = round(avg_mood / 2.0, 2) if avg_mood is not None else None
        util = to_float(wf.get("utilization_rate"))
        prod = to_float(wf.get("productivity_score"))
        org_eff = (
            round((util + prod) / 2.0, 1)
            if (util is not None and prod is not None)
            else (util if util is not None else prod)
        )

        items = [
            AnalyticsKPIItem(
                key=item["key"],
                label=item["label"],
                value=item["value"],
                change=item.get("change"),
                trend=item.get("trend", "NO_DATA"),
                category=item.get("category", "General"),
                available=bool(item.get("available", False)),
            )
            for item in dash.kpis
            if item["key"] in {"workforce_health", "attrition_risk", "hiring_efficiency", "payroll_health", "compliance_score"}
        ]

        active_domains = sum(
            1
            for flag in (
                kpi_map["workforce_health"]["available"],
                kpi_map["attrition_risk"]["available"],
                kpi_map["hiring_efficiency"]["available"],
                kpi_map["payroll_health"]["available"],
                kpi_map["compliance_score"]["available"],
                prod is not None,
            )
            if flag
        )

        return AnalyticsKPIsResponse(
            total_ai_insights=dash.summary.totalInsights,
            predictive_models_count=active_domains,
            workforce_health_score=kpi_map["workforce_health"]["value"],
            attrition_risk_pct=kpi_map["attrition_risk"]["value"],
            hiring_efficiency_pct=dash.recruitment.get("offerAcceptanceRate"),
            employee_satisfaction_score=satisfaction_5pt,
            payroll_health_pct=kpi_map["payroll_health"]["value"],
            compliance_score=kpi_map["compliance_score"]["value"],
            productivity_index=prod,
            organization_efficiency=org_eff,
            open_positions=int(kpi_map["open_positions"]["value"] or 0),
            active_employees=int(kpi_map["active_employees"]["value"] or 0),
            kpis=items,
        )

    async def get_headcount_forecast(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        department_id: Optional[uuid.UUID] = None,
        forecast_months: int = 6,
    ) -> HeadcountForecastResponse:
        """Fetch real headcount forecast breakdown."""
        cid = self._require_company(company_id)
        headcount_snap = await self.repo.get_employee_headcount_snapshot(
            cid, allowed_employee_ids=allowed_employee_ids, department_id=department_id
        )
        data = await self.repo.get_headcount_forecast(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            forecast_months=forecast_months,
            headcount_snap=headcount_snap,
        )
        total_emp = int(headcount_snap["active_employees"])
        end_forecast = data[-1]["forecast_headcount"] if data else total_emp
        growth_pct = (
            round(((end_forecast - total_emp) / total_emp) * 100.0, 1)
            if total_emp > 0
            else None
        )
        return HeadcountForecastResponse(
            current_headcount=total_emp,
            ai_forecast_headcount=end_forecast,
            growth_pct=growth_pct,
            hiring_impact=sum(item.get("hiring_impact", 0) for item in data),
            attrition_impact=sum(item.get("attrition_impact", 0) for item in data),
            forecast=[HeadcountForecastItem(**item) for item in data],
        )

    async def get_hiring_demand(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        date_range: Optional[str] = None,
    ) -> HiringDemandResponse:
        """Fetch real department hiring demand."""
        cid = self._require_company(company_id)
        resolved_start, resolved_end = validate_and_resolve_date_range(start_date, end_date, date_range)
        recruitment_stats, demand_data = await self.repo.get_recruitment_and_demand(
            cid, start_date=resolved_start, end_date=resolved_end
        )
        total_est_cost_nums: List[float] = []
        for item in demand_data:
            raw_cost = item.get("estimated_cost")
            if raw_cost:
                cleaned = re.sub(r"[^\d.]", "", str(raw_cost))
                val = to_float(cleaned)
                if val is not None:
                    total_est_cost_nums.append(val)
        total_cost_str = f"₹{int(round(sum(total_est_cost_nums))):,}" if total_est_cost_nums else None
        velocity = recruitment_stats.get("time_to_hire")

        return HiringDemandResponse(
            open_positions=int(recruitment_stats.get("open_positions") or 0),
            hiring_velocity=velocity,
            hiring_cost=total_cost_str,
            time_to_fill=velocity,
            demand=[HiringDemandItem(**item) for item in demand_data],
        )

    async def get_payroll_trend(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        date_range: Optional[str] = None,
    ) -> PayrollTrendResponse:
        """Fetch real payroll summary & trend."""
        cid = self._require_company(company_id)
        resolved_start, resolved_end = validate_and_resolve_date_range(start_date, end_date, date_range)
        payroll_stats, trend_data, _ = await self.repo.get_payroll_summary_and_trend(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            start_date=resolved_start,
            end_date=resolved_end,
        )
        return PayrollTrendResponse(
            monthly_payroll_cost=float(payroll_stats.get("monthly_payroll_cost") or 0.0),
            forecast_payroll_cost=safe_round(payroll_stats.get("forecast_payroll_cost"), 2),
            overtime_cost=float(payroll_stats.get("overtime_cost") or 0.0),
            cost_savings=safe_round(payroll_stats.get("cost_savings"), 2),
            budget_variance=safe_round(payroll_stats.get("budget_variance"), 1),
            payroll_health_pct=safe_round(payroll_stats.get("payroll_health_pct"), 1),
            has_data=bool(payroll_stats.get("has_data", False)),
            trend=[PayrollTrendItem(**item) for item in trend_data],
        )

    async def get_skill_gap(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
    ) -> SkillGapResponse:
        """Fetch real skill gap analysis."""
        cid = self._require_company(company_id)
        skill_gap_data = await self.repo.get_skill_gap(cid, allowed_employee_ids=allowed_employee_ids)
        return SkillGapResponse(
            total_skills_analyzed=len(skill_gap_data),
            critical_gaps_count=sum(
                1 for item in skill_gap_data if (to_float(item.get("gap_index")) or 0.0) > 1.0
            ),
            items=[SkillGapItem(**item) for item in skill_gap_data],
        )

    async def get_recruitment(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        date_range: Optional[str] = None,
    ) -> RecruitmentAnalyticsResponse:
        """Fetch real recruitment intelligence."""
        cid = self._require_company(company_id)
        resolved_start, resolved_end = validate_and_resolve_date_range(start_date, end_date, date_range)
        recruitment_stats = await self.repo.get_recruitment_statistics(
            cid, start_date=resolved_start, end_date=resolved_end
        )
        return RecruitmentAnalyticsResponse(
            pipeline_health=recruitment_stats.get("pipeline_health", "NO_DATA"),
            offer_acceptance_rate=safe_round(recruitment_stats.get("offer_acceptance_rate"), 1),
            time_to_hire=recruitment_stats.get("time_to_hire"),
            candidate_quality_score=safe_round(recruitment_stats.get("candidate_quality_score"), 2),
            open_positions=int(recruitment_stats.get("open_positions") or 0),
            total_applications=int(recruitment_stats.get("total_applications") or 0),
            sources=recruitment_stats.get("sources", []),
        )

    async def get_performance(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        date_range: Optional[str] = None,
    ) -> PerformanceAnalyticsResponse:
        """Fetch real performance intelligence."""
        cid = self._require_company(company_id)
        resolved_start, resolved_end = validate_and_resolve_date_range(start_date, end_date, date_range)
        perf = await self.repo.get_performance_statistics(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            start_date=resolved_start,
            end_date=resolved_end,
        )
        return PerformanceAnalyticsResponse(
            top_performers_count=int(perf.get("top_performers_count") or 0),
            low_performers_count=int(perf.get("low_performers_count") or 0),
            kpi_achievement_pct=safe_round(perf.get("kpi_achievement_pct"), 1),
            promotion_readiness_pct=safe_round(perf.get("promotion_readiness_pct"), 1),
            avg_rating=safe_round(perf.get("avg_rating"), 2),
            active_goals=int(perf.get("active_goals") or 0),
            completed_reviews=int(perf.get("completed_reviews") or 0),
            items=perf.get("items", []),
        )

    async def get_workforce(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        date_range: Optional[str] = None,
    ) -> WorkforceAnalyticsResponse:
        """Fetch real workforce intelligence."""
        cid = self._require_company(company_id)
        resolved_start, resolved_end = validate_and_resolve_date_range(start_date, end_date, date_range)
        wf = await self.repo.get_workforce_utilization(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            start_date=resolved_start,
            end_date=resolved_end,
        )
        return WorkforceAnalyticsResponse(
            utilization_rate=safe_round(wf.get("utilization_rate"), 1),
            productivity_score=safe_round(wf.get("productivity_score"), 1),
            workforce_health=safe_round(wf.get("workforce_health"), 1),
            active_employees=int(wf.get("total_employees") or 0),
        )

    async def get_health(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        date_range: Optional[str] = None,
    ) -> HealthAnalyticsResponse:
        """Fetch real employee health analytics."""
        cid = self._require_company(company_id)
        resolved_start, resolved_end = validate_and_resolve_date_range(start_date, end_date, date_range)
        health_stats = await self.repo.get_health_statistics(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            start_date=resolved_start,
            end_date=resolved_end,
        )
        return HealthAnalyticsResponse(
            burnout_risk_count=int(health_stats.get("burnout_risk_count") or 0),
            wellbeing_score=safe_round(health_stats.get("wellbeing_score"), 1),
            workload_balance=str(health_stats.get("workload_balance") or "NO_DATA"),
        )

    async def get_compliance(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        date_range: Optional[str] = None,
    ) -> ComplianceAnalyticsResponse:
        """Fetch real compliance analytics."""
        cid = self._require_company(company_id)
        resolved_start, resolved_end = validate_and_resolve_date_range(start_date, end_date, date_range)
        comp = await self.repo.get_compliance_statistics(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            start_date=resolved_start,
            end_date=resolved_end,
        )
        return ComplianceAnalyticsResponse(
            compliance_score=safe_round(comp.get("compliance_score"), 1),
            open_risks_count=int(comp.get("open_risks_count") or 0),
            missing_docs_count=int(comp.get("missing_docs_count") or 0),
            audit_readiness_pct=safe_round(comp.get("audit_readiness_pct"), 1),
        )

    async def get_attrition(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        date_range: Optional[str] = None,
    ) -> AttritionPredictionResponse:
        """Fetch real attrition prediction metrics and employee risk profiles."""
        cid = self._require_company(company_id)
        resolved_start, resolved_end = validate_and_resolve_date_range(start_date, end_date, date_range)
        attrition_stats = await self.repo.get_attrition_statistics(
            cid,
            allowed_employee_ids=allowed_employee_ids,
            start_date=resolved_start,
            end_date=resolved_end,
        )
        return AttritionPredictionResponse(
            high_risk_count=int(attrition_stats.get("high_risk_count") or 0),
            flight_risk_score=safe_round(attrition_stats.get("flight_risk_score"), 1),
            attrition_rate=safe_round(attrition_stats.get("attrition_rate"), 1),
            department_attrition=attrition_stats.get("department_attrition", []),
            items=[
                AttritionRiskItem(
                    employee_id=item["employee_id"],
                    employee_name=item["employee_name"],
                    department=item["department"],
                    flight_risk_score=item["flight_risk_score"],
                    risk_factors=item.get("risk_factors", []),
                    recommendation=item.get("recommendation"),
                )
                for item in attrition_stats.get("items", [])
            ],
        )

    async def get_summary(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        date_range: Optional[str] = None,
        include_payroll: bool = True,
    ) -> ExecutiveSummaryResponse:
        """Fetch real AI executive summary."""
        data = await self.get_dashboard(
            company_id=company_id,
            allowed_employee_ids=allowed_employee_ids,
            start_date=start_date,
            end_date=end_date,
            date_range=date_range,
            include_payroll=include_payroll,
        )
        return ExecutiveSummaryResponse(
            executive_summary=data.summary.executiveSummary,
            total_insights=data.summary.totalInsights,
            key_insights=data.summary.keyInsights,
            risks=data.summary.risks,
            opportunities=data.summary.opportunities,
            recommended_actions=data.summary.recommendations,
            priority_recommendations=data.summary.recommendations,
        )

    async def generate_analytics(
        self,
        payload: AnalyticsGeneratePayload,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
        include_payroll: bool = True,
    ) -> AnalyticsDashboardData:
        """Trigger analytics calculation with optional department and date_range filters."""
        return await self.get_dashboard(
            company_id=company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=payload.department_id,
            date_range=payload.date_range,
            include_payroll=include_payroll,
        )

    async def predict_analytics(
        self,
        payload: AnalyticsPredictPayload,
        company_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[Sequence[uuid.UUID]] = None,
    ) -> HeadcountForecastResponse:
        """Run predictive headcount simulation over real company baseline."""
        return await self.get_headcount_forecast(
            company_id=company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=payload.department_id,
            forecast_months=payload.forecast_months,
        )
