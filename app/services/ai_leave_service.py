"""Business logic and grounded AI service layer for the AI Leave Assistant module."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy import and_, case, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.services.validation_service import attendance_period_block_reason
from app.core.config import settings
from app.core.exceptions import AppException, BadRequestException, LLMUnavailableError, NotFoundException
from app.llm.client import get_llm_client
from app.llm.providers.base import ProviderRequestError
from app.llm.providers.registry import get_provider_registry
from app.llm.response_parser import ResponseParser
from app.models.core_modules import AIInteraction
from app.models.employee import Employee
from app.models.leave import LeaveRequest
from app.repositories.ai_leave_repository import AILeaveRepository, _dates_overlap
from app.repositories.leave_repository import LeaveRepository
from app.schemas.ai_leave import (
    ApprovalSuggestionItem,
    ConflictItem,
    ForecastItem,
    LeaveAnalyticsResponse,
    LeaveApprovalSuggestionsResponse,
    LeaveAssistantChatResponse,
    LeaveAssistantDashboardResponse,
    LeaveAssistantKPIItem,
    LeaveBalanceCardItem,
    LeaveChatHistoryItem,
    LeaveChatHistoryResponse,
    LeaveCompanySettingsSummary,
    LeaveConflictsResponse,
    LeaveDashboardResponse,
    LeaveDistributionResponse,
    LeaveEligibilityRequest,
    LeaveEligibilityResponse,
    LeaveForecastResponse,
    LeaveHolidayItem,
    LeavePolicyRuleItem,
    LeaveRequestDetailResponse,
    LeaveTrendsResponse,
    LeaveTypeDistributionItem,
    TeamAvailabilityResponse,
    TrendItem,
    UpcomingLeaveItem,
)
from app.services.leave_assistant_access import LeaveAssistantContext
from app.services.leave_service import LEAVE_BACKDATE_DAYS, calculate_leave_days, normalize_leave_type

logger = logging.getLogger(__name__)

_INJECTION_PATTERNS = [
    r"(?i)ignore\s+(all\s+)?(previous|prior)\s+instructions",
    r"(?i)system\s+prompt",
    r"(?i)override\s+(all\s+)?rules",
    r"(?i)jailbreak",
    r"(?i)developer\s+mode",
]


def _sanitize_prompt_text(text: str) -> str:
    cleaned = text.strip()
    for pat in _INJECTION_PATTERNS:
        cleaned = re.sub(pat, "[FILTERED]", cleaned)
    return cleaned


class AILeaveService:
    """Service coordinating PostgreSQL leave rules, RBAC scoping, and LLM reasoning."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = AILeaveRepository(session)
        self.leave_repo = LeaveRepository(session)

    @staticmethod
    def _is_ai_provider_ready() -> bool:
        try:
            reg = get_provider_registry()
            return len(reg.list_names()) > 0
        except Exception:
            return False

    # ── Scoped Metrics Methods (Shared across /ai/leave, /ai/leave-assistant, /ai-hub/leave-assistant) ──

    async def get_dashboard(
        self,
        company_id: Optional[uuid.UUID] = None,
        department_id: Optional[uuid.UUID] = None,
        *,
        allowed_employee_ids: Optional[List[uuid.UUID]] = None,
    ) -> LeaveDashboardResponse:
        if company_id is None:
            raise AppException(message="Company context required.", status_code=403)
        kpis = await self.repo.get_dashboard_kpis(
            company_id=company_id,
            department_id=department_id,
            allowed_employee_ids=allowed_employee_ids,
        )
        return LeaveDashboardResponse(
            pending_leave_requests=kpis["pending_leave_requests"],
            approved_requests=kpis["approved_requests"],
            rejected_requests=kpis["rejected_requests"],
            approval_suggestions_count=kpis["approval_suggestions_count"],
            leave_conflicts_count=kpis["leave_conflicts_count"],
            team_availability_percentage=kpis["team_availability_percentage"],
            average_approval_time_hours=kpis["average_approval_time_hours"],
            employees_on_leave_today=kpis["employees_on_leave_today"],
        )

    async def get_forecast(
        self,
        company_id: Optional[uuid.UUID] = None,
        group_by: str = "weekly",
        *,
        department_id: Optional[uuid.UUID] = None,
        weeks_ahead: int = 12,
        days_ahead: Optional[int] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        allowed_employee_ids: Optional[List[uuid.UUID]] = None,
    ) -> LeaveForecastResponse:
        if company_id is None:
            raise AppException(message="Company context required.", status_code=403)
        raw = await self.repo.get_forecast(
            company_id=company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            group_by=group_by,
            weeks_ahead=weeks_ahead,
            days_ahead=days_ahead,
            start_date=start_date,
            end_date=end_date,
        )
        return LeaveForecastResponse(**raw)

    async def get_distribution(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        department_id: Optional[uuid.UUID] = None,
        allowed_employee_ids: Optional[List[uuid.UUID]] = None,
    ) -> LeaveDistributionResponse:
        if company_id is None:
            raise AppException(message="Company context required.", status_code=403)
        dist = await self.repo.get_leave_distribution(
            company_id=company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
        )
        total = sum(int(d["count"]) for d in dist)
        return LeaveDistributionResponse(
            total_leaves=total,
            has_data=total > 0,
            distribution=[LeaveTypeDistributionItem(**d) for d in dist],
        )

    async def get_approval_suggestions(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        department_id: Optional[uuid.UUID] = None,
        allowed_employee_ids: Optional[List[uuid.UUID]] = None,
    ) -> LeaveApprovalSuggestionsResponse:
        if company_id is None:
            raise AppException(message="Company context required.", status_code=403)
        items = await self.repo.get_pending_leave_requests(
            company_id=company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
        )
        return LeaveApprovalSuggestionsResponse(
            total_pending=len(items),
            items=[ApprovalSuggestionItem(**it) for it in items],
        )

    async def get_conflicts(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        allowed_employee_ids: Optional[List[uuid.UUID]] = None,
    ) -> LeaveConflictsResponse:
        if company_id is None:
            raise AppException(message="Company context required.", status_code=403)
        if start_date is not None and end_date is not None and start_date > end_date:
            raise BadRequestException(message="start_date must be before or equal to end_date.")
        conflicts = await self.repo.get_leave_conflicts(
            company_id=company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=start_date,
            end_date=end_date,
        )
        return LeaveConflictsResponse(
            total_conflicts=len(conflicts),
            items=[ConflictItem(**c) for c in conflicts],
        )

    async def get_team_availability(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        department_id: Optional[uuid.UUID] = None,
        allowed_employee_ids: Optional[List[uuid.UUID]] = None,
        target_date: Optional[date] = None,
    ) -> TeamAvailabilityResponse:
        if company_id is None:
            raise AppException(message="Company context required.", status_code=403)
        data = await self.repo.get_team_availability(
            company_id=company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            target_date=target_date,
        )
        return TeamAvailabilityResponse(**data)

    async def get_trends(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        department_id: Optional[uuid.UUID] = None,
        allowed_employee_ids: Optional[List[uuid.UUID]] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        employee_id: Optional[uuid.UUID] = None,
        leave_type: Optional[str] = None,
        leave_status: str = "APPROVED",
        group_by: str = "monthly",
        location: Optional[str] = None,
        reporting_manager_id: Optional[uuid.UUID] = None,
    ) -> LeaveTrendsResponse:
        if company_id is None:
            raise AppException(message="Company context required.", status_code=403)
        trends_raw, _ = await self.repo.get_trends_and_analytics(
            company_id=company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=start_date,
            end_date=end_date,
            employee_id=employee_id,
            leave_type=leave_type,
            leave_status=leave_status,
            group_by=group_by,
            location=location,
            reporting_manager_id=reporting_manager_id,
        )
        return LeaveTrendsResponse(
            period=trends_raw["period"],
            has_data=bool(trends_raw["has_data"]),
            data=[TrendItem(**it) for it in trends_raw["data"]],
        )

    async def get_analytics(
        self,
        company_id: Optional[uuid.UUID] = None,
        *,
        department_id: Optional[uuid.UUID] = None,
        allowed_employee_ids: Optional[List[uuid.UUID]] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        employee_id: Optional[uuid.UUID] = None,
        leave_type: Optional[str] = None,
        leave_status: str = "APPROVED",
        location: Optional[str] = None,
        reporting_manager_id: Optional[uuid.UUID] = None,
    ) -> LeaveAnalyticsResponse:
        if company_id is None:
            raise AppException(message="Company context required.", status_code=403)
        _, analytics_raw = await self.repo.get_trends_and_analytics(
            company_id=company_id,
            allowed_employee_ids=allowed_employee_ids,
            department_id=department_id,
            start_date=start_date,
            end_date=end_date,
            employee_id=employee_id,
            leave_type=leave_type,
            leave_status=leave_status,
            location=location,
            reporting_manager_id=reporting_manager_id,
        )
        return LeaveAnalyticsResponse(**analytics_raw)

    async def get_leave_request_detail(
        self,
        leave_request_id: uuid.UUID,
        *,
        ctx: LeaveAssistantContext,
    ) -> LeaveRequestDetailResponse:
        """Fetch single Leave Request strictly enforcing company_id and RBAC hierarchy scope."""
        conditions = [
            LeaveRequest.id == leave_request_id,
            Employee.company_id == ctx.company_id,
            Employee.is_deleted.is_(False),
        ]
        if ctx.allowed_employee_ids is not None:
            conditions.append(LeaveRequest.employee_id.in_(ctx.allowed_employee_ids))
        if ctx.scope == "team":
            reason_column = case(
                (LeaveRequest.employee_id == ctx.employee_id, LeaveRequest.reason),
                else_=literal("Restricted to HR and the employee."),
            ).label("reason")
            rejection_column = case(
                (LeaveRequest.employee_id == ctx.employee_id, LeaveRequest.rejection_reason),
                else_=literal(None),
            ).label("rejection_reason")
        else:
            reason_column = LeaveRequest.reason
            rejection_column = LeaveRequest.rejection_reason
        row = (
            await self.session.execute(
                select(
                    LeaveRequest.id,
                    LeaveRequest.employee_id,
                    LeaveRequest.leave_type,
                    LeaveRequest.start_date,
                    LeaveRequest.end_date,
                    LeaveRequest.total_days,
                    reason_column,
                    LeaveRequest.status,
                    rejection_column,
                    LeaveRequest.created_at,
                    Employee.company_id,
                    Employee.first_name,
                    Employee.last_name,
                    Employee.department,
                )
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(and_(*conditions))
            )
        ).first()
        if not row:
            raise NotFoundException(message="Leave request not found.")

        return LeaveRequestDetailResponse(
            id=row.id,
            employee_id=row.employee_id,
            employee_name=f"{row.first_name or ''} {row.last_name or ''}".strip() or "Employee",
            department=str(row.department or "General"),
            leave_type=row.leave_type,
            start_date=row.start_date.strftime("%Y-%m-%d"),
            end_date=row.end_date.strftime("%Y-%m-%d"),
            total_days=float(row.total_days or 0),
            reason=row.reason,
            status=row.status,
            rejection_reason=row.rejection_reason,
            created_at=row.created_at.strftime("%Y-%m-%d %H:%M:%S") if row.created_at else "",
        )

    async def analyze_leave_request(
        self,
        leave_request_id: uuid.UUID,
        *,
        ctx: LeaveAssistantContext,
    ) -> ApprovalSuggestionItem:
        """Analyze a single leave request using real DB context + configured LLM (raises 503 if LLM fails)."""
        detail = await self.get_leave_request_detail(leave_request_id, ctx=ctx)
        if detail.status != "PENDING":
            raise BadRequestException(message="Only pending leave requests can be analyzed.", code="INVALID_LEAVE_STATE_TRANSITION")

        rules = await self.repo.get_company_leave_rules(ctx.company_id)
        balances, _ = await self.repo.get_employee_balances_read_only(
            ctx.company_id,
            detail.employee_id,
            target_date=date.fromisoformat(detail.start_date),
            company_policies=rules["policies"],
        )
        norm_type = normalize_leave_type(detail.leave_type)
        bal = next((b for b in balances if b["leave_type"] == norm_type), None)
        rem_days = float(bal.get("_raw_available_days", bal["remaining_days"])) if bal else None
        if rem_days is not None and detail.status == "PENDING":
            # The balance reader includes this request in pending reservations.
            rem_days += detail.total_days
        if rem_days is not None:
            rem_days = max(0.0, rem_days)

        team_avail = await self.repo.get_team_availability(
            ctx.company_id,
            allowed_employee_ids=ctx.allowed_employee_ids,
        )
        avail_pct = team_avail.get("availability_percentage")
        def unavailable() -> ApprovalSuggestionItem:
            return ApprovalSuggestionItem(
                leave_request_id=detail.id, employee_id=detail.employee_id,
                employee_name=detail.employee_name, department=detail.department,
                leave_type=norm_type, start_date=detail.start_date, end_date=detail.end_date,
                total_days=detail.total_days, recommendation="ANALYSIS_UNAVAILABLE",
                confidence_score=None, analysis_source="UNAVAILABLE",
                reason="AI analysis is unavailable; a human must assess the request.",
                leave_balance_remaining=rem_days, team_availability_pct=avail_pct,
            )
        if bal is None:
            return ApprovalSuggestionItem(
                leave_request_id=detail.id,
                employee_id=detail.employee_id,
                employee_name=detail.employee_name,
                department=detail.department,
                leave_type=norm_type,
                start_date=detail.start_date,
                end_date=detail.end_date,
                total_days=detail.total_days,
                recommendation="MANUAL_REVIEW_REQUIRED",
                confidence_score=None,
                analysis_source="DETERMINISTIC_ONLY",
                reason="No employee leave allocation is configured for this leave type.",
                leave_balance_remaining=None,
                team_availability_pct=avail_pct,
            )

        prompt = (
            "Evaluate this HRMS leave application using strictly the verified numbers below. "
            "Never recommend bypassing company leave balance or team coverage limits.\n"
            f"Employee: {detail.employee_name} ({detail.department})\n"
            f"Leave Type: {detail.leave_type}\n"
            f"Dates: {detail.start_date} to {detail.end_date} ({detail.total_days} days)\n"
            f"Remaining Balance: {rem_days if rem_days is not None else 'Not configured'}\n"
            f"Current Team Availability: {f'{avail_pct}%' if avail_pct is not None else 'No data'}\n"
            f"Reason: {_sanitize_prompt_text(detail.reason)}\n\n"
            'Return ONLY valid JSON: {"recommendation": "RECOMMEND_APPROVAL|RECOMMEND_REJECTION|MANUAL_REVIEW_REQUIRED", '
            '"confidence_score": <0-100>, "reason": "<concise explanation>"}'
        )

        try:
            llm = get_llm_client()
            res_text = await asyncio.wait_for(
                llm.complete(prompt=prompt, json_mode=True, temperature=0.1),
                timeout=12.0,
            )
        except (LLMUnavailableError, ProviderRequestError, asyncio.TimeoutError) as exc:
            logger.warning("LLM leave analysis unavailable: %s", type(exc).__name__)
            return unavailable()
        except Exception as exc:
            logger.error("Unexpected LLM failure in analyze_leave_request: %s", type(exc).__name__)
            return unavailable()

        parsed = ResponseParser.extract_json_object(res_text or "")
        if not isinstance(parsed, dict):
            logger.warning("LLM leave analysis returned malformed JSON")
            return unavailable()

        rec = parsed.get("recommendation")
        reason = parsed.get("reason")
        score = parsed.get("confidence_score")
        if (
            rec not in {"RECOMMEND_APPROVAL", "RECOMMEND_REJECTION", "MANUAL_REVIEW_REQUIRED"}
            or not isinstance(reason, str) or not reason.strip() or len(reason) > 500
            or isinstance(score, bool) or not isinstance(score, (int, float))
            or not math.isfinite(score) or not 0 <= score <= 100
        ):
            logger.warning("LLM leave analysis returned invalid schema")
            return unavailable()

        source = "AI"
        # Deterministic policy validation overrides an unsafe AI response.
        if rem_days is not None and rem_days < detail.total_days and not rules["settings"]["allow_negative_balance"]:
            rec = "MANUAL_REVIEW_REQUIRED"
            reason = "Available leave balance is below the requested duration; human policy review required."
            score = None
            source = "DETERMINISTIC_ONLY"

        return ApprovalSuggestionItem(
            leave_request_id=detail.id,
            employee_id=detail.employee_id,
            employee_name=detail.employee_name,
            department=detail.department,
            leave_type=norm_type,
            start_date=detail.start_date,
            end_date=detail.end_date,
            total_days=detail.total_days,
            recommendation=rec,
            confidence_score=score,
            analysis_source=source,
            reason=reason.strip(),
            leave_balance_remaining=rem_days,
            team_availability_pct=avail_pct,
        )

    # ── Unified Leave Assistant Dashboard + Eligibility + Chat ────────────────────────────────

    async def get_unified_dashboard(
        self,
        ctx: LeaveAssistantContext,
        *,
        department_id: Optional[uuid.UUID] = None,
    ) -> LeaveAssistantDashboardResponse:
        """Assemble the complete role-scoped Leave Assistant workspace in one request."""
        cid = ctx.company_id
        holidays = await self.repo.get_company_holidays(cid, start_date=date.today(), limit=20)
        rules = await self.repo.get_company_leave_rules(cid)

        kpis_raw = await self.repo.get_dashboard_kpis(
            cid,
            allowed_employee_ids=ctx.allowed_employee_ids,
            department_id=department_id,
            holidays=holidays if ctx.can_view_team else [],
        )
        dist = await self.repo.get_leave_distribution(
            cid,
            allowed_employee_ids=ctx.allowed_employee_ids,
            department_id=department_id,
        )
        forecast_raw = await self.repo.get_forecast(
            cid,
            allowed_employee_ids=ctx.allowed_employee_ids,
            department_id=department_id,
            weeks_ahead=12,
        )
        upcoming_leaves = await self.repo.get_upcoming_leaves(
            cid,
            allowed_employee_ids=ctx.allowed_employee_ids,
            department_id=department_id,
            limit=20,
        )
        trends_raw, analytics_raw = await self.repo.get_trends_and_analytics(
            cid,
            allowed_employee_ids=ctx.allowed_employee_ids,
            department_id=department_id,
        )

        # Caller personal balances if they have an active Employee profile
        balances: List[Dict[str, Any]] = []
        comp_off_days = 0.0
        if ctx.employee_id is not None:
            balances, comp_off_days = await self.repo.get_employee_balances_read_only(
                cid,
                ctx.employee_id,
                company_policies=rules["policies"],
            )

        # Manager / HR Admin exclusive team data
        pending_suggestions: List[Dict[str, Any]] = []
        conflicts: List[Dict[str, Any]] = []
        team_availability: Optional[Dict[str, Any]] = None
        if ctx.can_view_team:
            pending_suggestions = await self.repo.get_pending_leave_requests(
                cid,
                allowed_employee_ids=ctx.allowed_employee_ids,
                department_id=department_id,
                holidays=holidays,
            )
            conflicts = await self.repo.get_leave_conflicts(
                cid,
                allowed_employee_ids=ctx.allowed_employee_ids,
                department_id=department_id,
                holidays=holidays,
            )
            team_availability = await self.repo.get_team_availability(
                cid,
                allowed_employee_ids=ctx.allowed_employee_ids,
                department_id=department_id,
            )

        chat_hist = await self.repo.get_chat_history(cid, ctx.user_id, limit=10, page=1)

        total_rem = round(sum(float(b["remaining_days"]) for b in balances), 1) if balances else None
        avail_pct = kpis_raw["team_availability_percentage"]

        if ctx.can_view_team:
            kpi_cards = [
                LeaveAssistantKPIItem(
                    key="pending_requests",
                    label="Pending Requests",
                    score=kpis_raw["pending_leave_requests"],
                    value=kpis_raw["pending_leave_requests"],
                    hint="Applications awaiting review",
                    icon="FileText",
                    invert=True,
                    available=True,
                ),
                LeaveAssistantKPIItem(
                    key="approval_suggestions",
                    label="Approval Suggestions",
                    score=0,
                    value=0,
                    hint="No AI recommendation is generated for the pending queue",
                    icon="CheckCircle2",
                    available=True,
                ),
                LeaveAssistantKPIItem(
                    key="conflicts_detected",
                    label="Conflicts Detected",
                    score=len(conflicts),
                    value=len(conflicts),
                    hint="Overlapping leaves & holidays flagged",
                    icon="AlertTriangle",
                    invert=True,
                    available=True,
                ),
                LeaveAssistantKPIItem(
                    key="team_availability",
                    label="Team Availability",
                    score=f"{avail_pct:.1f}%" if avail_pct is not None else None,
                    value=avail_pct,
                    hint="Staff capacity today",
                    icon="Users",
                    available=avail_pct is not None,
                ),
            ]
        else:
            kpi_cards = [
                LeaveAssistantKPIItem(
                    key="remaining_balance",
                    label="Available Leave Days",
                    score=total_rem,
                    value=total_rem,
                    hint="Across active leave balances",
                    icon="CalendarRange",
                    available=total_rem is not None,
                ),
                LeaveAssistantKPIItem(
                    key="pending_requests",
                    label="My Pending Requests",
                    score=kpis_raw["pending_leave_requests"],
                    value=kpis_raw["pending_leave_requests"],
                    hint="Awaiting manager approval",
                    icon="FileText",
                    invert=True,
                    available=True,
                ),
                LeaveAssistantKPIItem(
                    key="approved_requests",
                    label="Approved Leaves",
                    score=kpis_raw["approved_requests"],
                    value=kpis_raw["approved_requests"],
                    hint="Approved applications on record",
                    icon="CheckCircle2",
                    available=True,
                ),
                LeaveAssistantKPIItem(
                    key="upcoming_holidays",
                    label="Upcoming Holidays",
                    score=len(holidays),
                    value=len(holidays),
                    hint="Company holiday calendar",
                    icon="TrendingUp",
                    available=True,
                ),
            ]

        forecast_chart_rows = [
            {
                "w": pt["period_label"],
                "leaves": pt["expected_leave_days"],
                "req": pt["scheduled_requests"],
                "conf": pt["conflicts_count"],
                "period_label": pt["period_label"],
                "expected_leave_days": pt["expected_leave_days"],
                "peak_risk_level": pt["peak_risk_level"],
                "affected_department": pt["affected_department"],
            }
            for pt in forecast_raw["data"]
            if forecast_raw["has_data"]
        ]
        dist_chart_rows = [
            {
                "t": d["leave_type"],
                "days": d["days_taken"],
                "type": d["leave_type"],
                "leave_type": d["leave_type"],
                "count": d["count"],
                "percentage": d["percentage"],
                "pct": d["percentage"],
                "days_taken": d["days_taken"],
            }
            for d in dist
        ]

        now_iso = datetime.now(timezone.utc).isoformat()
        summary_block = {
            "totalRequests": kpis_raw["total_leaves"],
            "pendingRequests": kpis_raw["pending_leave_requests"],
            "approvedRequests": kpis_raw["approved_requests"],
            "rejectedRequests": kpis_raw["rejected_requests"],
            "approvalSuggestions": 0,
            "conflictsDetected": len(conflicts) if ctx.can_view_team else 0,
            "teamAvailability": f"{avail_pct:.1f}%" if (ctx.can_view_team and avail_pct is not None) else None,
            "averageApprovalTimeHours": kpis_raw["average_approval_time_hours"],
            "employeesOnLeaveToday": kpis_raw["employees_on_leave_today"],
            "lastAnalysis": now_iso,
        }

        has_data = any([
            kpis_raw["total_leaves"] > 0,
            len(balances) > 0,
            len(rules["policies"]) > 0,
            len(holidays) > 0,
            (kpis_raw["total_employees"] > 0 and ctx.can_view_team),
        ])

        return LeaveAssistantDashboardResponse(
            has_data=has_data,
            scope=ctx.scope,
            role=ctx.role,
            can_approve=ctx.can_approve,
            can_view_team=ctx.can_view_team,
            lastUpdated=now_iso,
            summary=summary_block,
            kpis=kpi_cards,
            forecast=forecast_chart_rows,
            distribution=dist_chart_rows,
            balances=[
                LeaveBalanceCardItem(**{k: v for k, v in b.items() if not k.startswith("_")})
                for b in balances
            ],
            comp_off_available_days=comp_off_days,
            policies=[LeavePolicyRuleItem(**p) for p in rules["policies"]],
            settings=LeaveCompanySettingsSummary(**rules["settings"]),
            upcoming_leaves=[UpcomingLeaveItem(**u) for u in upcoming_leaves],
            upcoming_holidays=[
                LeaveHolidayItem(
                    id=h.get("id"),
                    name=h["name"],
                    holiday_date=h["holiday_date"],
                    day_of_week=h["day_of_week"],
                    holiday_type=h["holiday_type"],
                )
                for h in holidays
            ],
            pending_suggestions=[ApprovalSuggestionItem(**p) for p in pending_suggestions],
            conflicts=[ConflictItem(**c) for c in conflicts],
            team_availability=TeamAvailabilityResponse(**team_availability) if team_availability else None,
            utilization_analytics=LeaveAnalyticsResponse(**analytics_raw),
            trends=[TrendItem(**t) for t in trends_raw["data"]],
            chat_history=[LeaveChatHistoryItem(**item) for item in chat_hist["items"]],
            ai_provider_available=self._is_ai_provider_ready(),
        )

    async def check_leave_eligibility(
        self,
        ctx: LeaveAssistantContext,
        payload: LeaveEligibilityRequest,
    ) -> LeaveEligibilityResponse:
        """Verify leave eligibility against company policies, balances, holidays, weekly offs, and team hierarchy."""
        target_emp_id = payload.employee_id or ctx.employee_id
        if not target_emp_id:
            raise BadRequestException(message="Employee profile is required for leave eligibility checks.")
        if ctx.allowed_employee_ids is not None and target_emp_id not in ctx.allowed_employee_ids:
            raise AppException(
                message="Access denied: Cannot check leave eligibility for employees outside your scope.",
                status_code=403,
            )

        emp_info = await self.repo.get_employee_non_pii(ctx.company_id, target_emp_id)
        if not emp_info:
            raise NotFoundException(message="Employee profile not found.")

        ltype = normalize_leave_type(payload.leave_type)
        rules = await self.repo.get_company_leave_rules(ctx.company_id)
        settings_cfg = rules["settings"]

        violations: List[str] = []
        warnings: List[str] = []

        if payload.start_date > payload.end_date:
            raise BadRequestException(message="Start date must be earlier than or equal to end date.")

        calendar_days = float(calculate_leave_days(payload.start_date, payload.end_date))
        if payload.is_half_day:
            if payload.start_date != payload.end_date:
                violations.append("Half-day leave must start and end on the same date.")
            if not settings_cfg["allow_half_day_leave"]:
                violations.append("Half-day leave is disabled by company leave settings.")
            requested_days = 0.5
        else:
            requested_days = calendar_days

        if calendar_days > settings_cfg["max_consecutive_leave_days"]:
            violations.append(
                f"Requested duration ({calendar_days:.0f} days) exceeds company maximum of "
                f"{settings_cfg['max_consecutive_leave_days']} consecutive days."
            )

        joining_dt = emp_info.get("joining_date")
        if joining_dt and payload.start_date < joining_dt:
            violations.append(f"Leave start date ({payload.start_date}) precedes joining date ({joining_dt}).")

        if emp_info.get("employment_status") == "PROBATION":
            warnings.append("Employee is currently on probation; manager review applies.")

        if ctx.role not in ("hr_admin", "super_admin"):
            min_past = date.today() - timedelta(days=LEAVE_BACKDATE_DAYS)
            if payload.start_date < min_past:
                violations.append(
                    f"Leave cannot be applied more than {LEAVE_BACKDATE_DAYS} days in the past."
                )

        # Payroll/attendance lock check
        dummy_block_msg: Optional[str] = None
        try:
            from app.attendance.services.validation_service import assert_attendance_period_editable
            period = await assert_attendance_period_editable(
                self.session,
                ctx.company_id,
                payload.start_date,
                action="apply for leave",
            )
            block_reason = attendance_period_block_reason(period)
            if block_reason:
                dummy_block_msg = block_reason
        except AppException as exc:
            dummy_block_msg = exc.message
        if dummy_block_msg:
            violations.append(dummy_block_msg)

        # Holidays & weekly offs inside requested range
        holidays = await self.repo.get_company_holidays(
            ctx.company_id,
            start_date=payload.start_date,
            end_date=payload.end_date,
            limit=50,
        )
        holiday_dates = {date.fromisoformat(h["holiday_date"]) for h in holidays}
        weekly_off_names = set(settings_cfg["weekly_offs"])

        working_days_count = 0
        weekly_offs_hit: List[str] = []
        span = min(366, (payload.end_date - payload.start_date).days + 1)
        for offset in range(span):
            d = payload.start_date + timedelta(days=offset)
            day_name = d.strftime("%A")
            if day_name in weekly_off_names:
                weekly_offs_hit.append(f"{d.isoformat()} ({day_name})")
                continue
            if d in holiday_dates:
                continue
            working_days_count += 1

        if holidays:
            warnings.append(f"Requested range overlaps {len(holidays)} company holiday(s).")
        if weekly_offs_hit:
            warnings.append(f"Includes {len(weekly_offs_hit)} configured weekly off day(s).")

        # Self overlap check
        has_overlap = await self.leave_repo.check_leave_overlap(target_emp_id, payload.start_date, payload.end_date)
        if has_overlap:
            violations.append("An active PENDING or APPROVED leave already overlaps these dates.")

        # Real balance & policy rules check
        balances, _ = await self.repo.get_employee_balances_read_only(
            ctx.company_id,
            target_emp_id,
            target_date=payload.start_date,
            company_policies=rules["policies"],
        )
        bal = next((b for b in balances if b["leave_type"] == ltype), None)
        comp_pol = next((p for p in rules["policies"] if normalize_leave_type(p["leave_type"]) == ltype), None)

        if not bal and not comp_pol:
            violations.append(f"No configured leave balance or company policy found for '{ltype}'.")
            avail_bal = 0.0
            pending_res = 0.0
        else:
            avail_bal = float(bal["remaining_days"]) if bal else float(comp_pol["days_allowed"])
            pending_res = float(bal["pending_days"]) if bal else 0.0
            if avail_bal < requested_days and not settings_cfg["allow_negative_balance"]:
                violations.append(
                    f"Insufficient balance for {ltype}: {avail_bal:.1f} day(s) available, "
                    f"{requested_days:.1f} requested."
                )

            overrides = (bal or {}).get("_policy_overrides") or {}
            notice_days = overrides.get("min_advance_notice_days")
            if notice_days is None and comp_pol:
                notice_days = comp_pol["min_advance_notice_days"]
            if notice_days and (payload.start_date - date.today()).days < int(notice_days):
                warnings.append(
                    f"Policy requires {int(notice_days)} day(s) advance notice for {ltype}."
                )

        # Team overlap & reporting manager availability
        team_leaves = (
            await self.session.execute(
                select(LeaveRequest.employee_id, LeaveRequest.start_date, LeaveRequest.end_date)
                .select_from(LeaveRequest)
                .join(Employee, LeaveRequest.employee_id == Employee.id)
                .where(
                    and_(
                        Employee.company_id == ctx.company_id,
                        Employee.is_deleted == False,  # noqa: E712
                        Employee.department == emp_info["department"],
                        LeaveRequest.employee_id != target_emp_id,
                        func.upper(LeaveRequest.status).in_(("APPROVED", "PENDING")),
                        LeaveRequest.start_date <= payload.end_date,
                        LeaveRequest.end_date >= payload.start_date,
                    )
                )
            )
        ).fetchall()
        team_overlap_cnt = len({r.employee_id for r in team_leaves if _dates_overlap(payload.start_date, payload.end_date, r.start_date, r.end_date)})
        if team_overlap_cnt > 0:
            warnings.append(
                f"{team_overlap_cnt} team member(s) in {emp_info['department']} have overlapping leave."
            )

        mgr_on_leave = False
        mgr_emp_id = emp_info.get("manager_emp_id")
        if mgr_emp_id:
            mgr_hit = (
                await self.session.execute(
                    select(LeaveRequest.id)
                    .where(
                        and_(
                            LeaveRequest.employee_id == mgr_emp_id,
                            func.upper(LeaveRequest.status).in_(("APPROVED", "PENDING")),
                            LeaveRequest.start_date <= payload.end_date,
                            LeaveRequest.end_date >= payload.start_date,
                        )
                    )
                    .limit(1)
                )
            ).first()
            mgr_on_leave = mgr_hit is not None
            if mgr_on_leave:
                warnings.append("Your reporting manager is scheduled on leave during this window.")

        rem_after = round(avail_bal - requested_days, 1)
        return LeaveEligibilityResponse(
            eligible=len(violations) == 0,
            leave_type=ltype,
            start_date=payload.start_date.isoformat(),
            end_date=payload.end_date.isoformat(),
            requested_calendar_days=requested_days,
            working_days_count=0 if payload.is_half_day and working_days_count == 0 else working_days_count,
            available_balance=round(avail_bal, 1),
            pending_reserved_days=round(pending_res, 1),
            remaining_after_request=rem_after,
            requires_manager_approval=bool(settings_cfg["require_manager_approval"]),
            manager_on_leave=mgr_on_leave,
            team_overlap_count=team_overlap_cnt,
            holidays_in_range=[
                LeaveHolidayItem(
                    id=h.get("id"),
                    name=h["name"],
                    holiday_date=h["holiday_date"],
                    day_of_week=h["day_of_week"],
                    holiday_type=h["holiday_type"],
                )
                for h in holidays
            ],
            weekly_offs_in_range=weekly_offs_hit,
            violations=violations,
            warnings=warnings,
            ai_note=(
                "Eligible under configured company policy; standard manager approval still applies."
                if len(violations) == 0
                else violations[0]
            ),
        )

    async def ask_leave_assistant(
        self,
        ctx: LeaveAssistantContext,
        query: str,
    ) -> LeaveAssistantChatResponse:
        """Answer policy/balance questions grounded in real PostgreSQL data; fails cleanly (503) if AI provider fails."""
        sanitized_q = _sanitize_prompt_text(query)
        if len(sanitized_q) < 2:
            raise BadRequestException(message="Query must contain at least 2 characters.")

        rules = await self.repo.get_company_leave_rules(ctx.company_id)
        holidays = await self.repo.get_company_holidays(ctx.company_id, start_date=date.today(), limit=15)
        balances: List[Dict[str, Any]] = []
        comp_off = 0.0
        upcoming: List[Dict[str, Any]] = []
        if ctx.employee_id:
            balances, comp_off = await self.repo.get_employee_balances_read_only(
                ctx.company_id,
                ctx.employee_id,
                company_policies=rules["policies"],
            )
            upcoming = await self.repo.get_upcoming_leaves(
                ctx.company_id,
                allowed_employee_ids=[ctx.employee_id],
                limit=5,
            )

        policies_text = (
            "\n".join(
                f"- {p['name']} ({p['leave_type']}): {p['days_allowed']} days/yr, "
                f"notice={p['min_advance_notice_days']}d, sandwich={p['sandwich_rule_enabled']}"
                for p in rules["policies"]
            )
            if rules["policies"]
            else "No custom company LeavePolicy records are configured in the database."
        )
        bal_text = (
            "\n".join(
                f"- {b['leave_type']}: allocated={b['allocated_days']}, used={b['used_days']}, "
                f"pending={b['pending_days']}, remaining={b['remaining_days']}"
                for b in balances
            )
            if balances
            else "No employee leave balance allocations recorded yet."
        )
        hol_text = (
            ", ".join(f"{h['holiday_date']} ({h['name']})" for h in holidays[:10])
            if holidays
            else "No upcoming company holidays recorded."
        )
        settings_cfg = rules["settings"]

        system_msg = (
            "You are the OFC360 HRMS Leave Assistant. Answer ONLY using the verified PostgreSQL records below. "
            "Never invent leave policies, balances, or holidays that are not listed. Never claim a leave is auto-approved.\n\n"
            f"Caller Role/Scope: {ctx.role} ({ctx.scope})\n"
            f"Company Leave Settings: half_day={settings_cfg['allow_half_day_leave']}, "
            f"negative_balance={settings_cfg['allow_negative_balance']}, "
            f"require_manager_approval={settings_cfg['require_manager_approval']}, "
            f"carry_forward={settings_cfg['carry_forward_enabled']} (limit={settings_cfg['carry_forward_limit']}), "
            f"working_days={settings_cfg['working_days'] or 'Not configured'}\n\n"
            f"Configured Company Leave Policies:\n{policies_text}\n\n"
            f"Caller Leave Balances (Comp-Off={comp_off} days):\n{bal_text}\n\n"
            f"Upcoming Company Holidays:\n{hol_text}\n\n"
            f"Caller Upcoming Leaves: {len(upcoming)}"
        )

        chosen_model = getattr(settings, "OLLAMA_MODEL", "qwen3:30b")
        answer_clean = self._build_grounded_leave_answer(
            query=sanitized_q,
            rules=rules,
            balances=balances,
            comp_off=comp_off,
            holidays=holidays,
            upcoming=upcoming,
            fast_path_only=True,
        )
        if answer_clean:
            chosen_model = "grounded-fast-path"
        else:
            llm = get_llm_client()
            try:
                answer = await asyncio.wait_for(
                    llm.chat(
                        messages=[
                            {"role": "system", "content": system_msg},
                            {"role": "user", "content": sanitized_q},
                        ],
                        model=chosen_model,
                        temperature=0.2,
                    ),
                    timeout=4.5,
                )
                answer_clean = (answer or "").strip()
            except (LLMUnavailableError, ProviderRequestError, asyncio.TimeoutError) as exc:
                logger.warning("Leave Assistant AI provider fallback triggered: %s", exc)
            except Exception as exc:
                logger.warning("Unexpected Leave Assistant AI fallback triggered: %s", exc)

            if not answer_clean:
                chosen_model = "grounded-fallback"
                answer_clean = self._build_grounded_leave_answer(
                    query=sanitized_q,
                    rules=rules,
                    balances=balances,
                    comp_off=comp_off,
                    holidays=holidays,
                    upcoming=upcoming,
                    fast_path_only=False,
                )

        tokens = (len(sanitized_q) + len(answer_clean)) // 4
        interaction = AIInteraction(
            id=uuid.uuid4(),
            company_id=ctx.company_id,
            user_id=ctx.user_id,
            module="leave_assistant",
            prompt=sanitized_q,
            response=answer_clean,
            model_name=chosen_model,
            tokens_used=tokens,
            metadata_json={"scope": ctx.scope, "role": ctx.role},
        )
        self.session.add(interaction)
        await self.session.commit()
        await self.session.refresh(interaction)

        return LeaveAssistantChatResponse(
            id=str(interaction.id),
            query=sanitized_q,
            answer=answer_clean,
            model=chosen_model,
            tokens_used=tokens,
            created_at=interaction.created_at.isoformat() if interaction.created_at else datetime.now(timezone.utc).isoformat(),
            grounded_policies_count=len(rules["policies"]),
            grounded_holidays_count=len(holidays),
        )

    @staticmethod
    def _build_grounded_leave_answer(
        *,
        query: str,
        rules: Dict[str, Any],
        balances: List[Dict[str, Any]],
        comp_off: float,
        holidays: List[Dict[str, Any]],
        upcoming: List[Dict[str, Any]],
        fast_path_only: bool = False,
    ) -> str:
        """Synthesize a fast grounded response from verified PostgreSQL leave records."""
        q_lower = query.lower()
        sections: List[str] = []

        if any(k in q_lower for k in ("balance", "remaining", "left", "available", "comp", "days")):
            if balances:
                bal_lines = [
                    f"- {b['leave_type']}: {b['remaining_days']} remaining "
                    f"(allocated {b['allocated_days']}, used {b['used_days']}, pending {b['pending_days']})"
                    for b in balances
                ]
                sections.append("Your current leave balances:\n" + "\n".join(bal_lines))
            else:
                sections.append("No leave balance allocations are recorded for your profile yet.")
            if comp_off:
                sections.append(f"Comp-off balance: {comp_off} days.")

        if any(k in q_lower for k in ("policy", "policies", "rule", "notice", "sandwich", "carry", "half")):
            if rules.get("policies"):
                pol_lines = [
                    f"- {p['name']} ({p['leave_type']}): {p['days_allowed']} days/yr, "
                    f"min notice {p['min_advance_notice_days']}d"
                    for p in rules["policies"]
                ]
                sections.append("Configured company leave policies:\n" + "\n".join(pol_lines))
            else:
                sections.append("No custom company leave policies are configured.")

        if any(k in q_lower for k in ("holiday", "holidays", "day off", "days off")):
            if holidays:
                hol_lines = [f"- {h['holiday_date']}: {h['name']}" for h in holidays[:10]]
                sections.append("Upcoming company holidays:\n" + "\n".join(hol_lines))
            else:
                sections.append("No upcoming company holidays are recorded.")

        if not sections and fast_path_only:
            return ""

        if not sections:
            bal_summary = (
                ", ".join(f"{b['leave_type']}: {b['remaining_days']}d left" for b in balances)
                if balances
                else "No balances recorded"
            )
            sections.append(
                f"Leave summary — Balances: {bal_summary} (Comp-Off: {comp_off}d). "
                f"Policies configured: {len(rules.get('policies') or [])}. "
                f"Upcoming holidays: {len(holidays)}. Upcoming approved/pending leaves: {len(upcoming)}."
            )

        return "\n\n".join(sections)

    async def get_chat_history(
        self,
        ctx: LeaveAssistantContext,
        *,
        page: int = 1,
        limit: int = 20,
    ) -> LeaveChatHistoryResponse:
        hist = await self.repo.get_chat_history(ctx.company_id, ctx.user_id, page=page, limit=limit)
        return LeaveChatHistoryResponse(
            total=hist["total"],
            page=hist["page"],
            limit=hist["limit"],
            items=[LeaveChatHistoryItem(**item) for item in hist["items"]],
        )
