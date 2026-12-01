"""AI Assistant business services leveraging the shared LLMService abstraction with RAG grounding."""

from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, List, Optional
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ai.llm_service import LLMService

logger = logging.getLogger(__name__)


class AIAssistantsCoreService:
    """Unified service powering Leave Assistant, Meeting Intelligence, Performance Coach, and Policy Assistant."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.llm = LLMService(session)

    # ── Leave Assistant ────────────────────────────────────────────────────────

    async def query_leave(
        self, prompt: str, user_id: Optional[uuid.UUID], company_id: Optional[uuid.UUID]
    ) -> Dict[str, Any]:
        from app.repositories.ai_leave_repository import AILeaveRepository
        from app.repositories.leave_repository import LeaveRepository

        user_context: Dict[str, Any] = {}
        if company_id:
            repo = AILeaveRepository(self.session)
            rules = await repo.get_company_leave_rules(company_id)
            hols = await repo.get_company_holidays(company_id, limit=10)
            user_context["policies"] = [
                {
                    "name": p["name"],
                    "leave_type": p["leave_type"],
                    "days_allowed": p["days_allowed"],
                    "min_advance_notice_days": p["min_advance_notice_days"],
                }
                for p in rules["policies"]
            ]
            user_context["settings"] = rules["settings"]
            user_context["upcoming_holidays"] = [
                {"date": h["holiday_date"], "name": h["name"]} for h in hols
            ]
            if user_id:
                emp_id = await LeaveRepository(self.session).get_employee_id_by_user_id(user_id)
                if emp_id:
                    bals, comp_off = await repo.get_employee_balances_read_only(
                        company_id, emp_id, company_policies=rules["policies"]
                    )
                    user_context["balances"] = [
                        {k: v for k, v in b.items() if not k.startswith("_")} for b in bals
                    ]
                    user_context["comp_off_available_days"] = comp_off

        persona = (
            "You are OFC360 HRMS Leave Assistant. Answer leave policy, entitlement, holiday calendar, "
            "and carry-forward questions using strictly the verified company rules and employee balance context. "
            "Never fabricate policies, balances, or auto-approvals."
        )
        return await self.llm.generate_response(
            module="leave_assistant",
            prompt=prompt,
            system_persona=persona,
            company_id=company_id,
            user_id=user_id,
            category="leave",
            user_context=user_context or None,
        )

    async def apply_leave_nl(
        self,
        nl_prompt: str,
        user_id: Optional[uuid.UUID],
        company_id: Optional[uuid.UUID],
        *,
        leave_type: Optional[str] = None,
        start_date_str: Optional[str] = None,
        end_date_str: Optional[str] = None,
        role: str = "employee",
    ) -> Dict[str, Any]:
        import re
        from datetime import date
        from app.core.exceptions import BadRequestException
        from app.models.employee import Employee
        from app.schemas.leave import LeaveRequestCreate
        from app.services.leave_service import LeaveService, normalize_leave_type
        from sqlalchemy import and_, select

        if not user_id or not company_id:
            raise BadRequestException(message="Authenticated company employee context is required to apply for leave.")

        emp_id = (
            await self.session.execute(
                select(Employee.id).where(
                    and_(
                        Employee.user_id == user_id,
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,  # noqa: E712
                    )
                )
            )
        ).scalar_one_or_none()
        if not emp_id:
            raise BadRequestException(message="Active employee profile not found in your company.")

        extracted_dates = re.findall(r"\b(\d{4}-\d{2}-\d{2})\b", nl_prompt or "")
        s_raw = start_date_str or (extracted_dates[0] if extracted_dates else None)
        e_raw = end_date_str or (extracted_dates[1] if len(extracted_dates) > 1 else s_raw)

        ltype_raw = leave_type
        if not ltype_raw and nl_prompt:
            lowered = nl_prompt.lower()
            for kw, canonical in (
                ("sick", "Sick Leave"),
                ("medical", "Sick Leave"),
                ("casual", "Casual Leave"),
                ("vacation", "Vacation Leave"),
                ("privilege", "Vacation Leave"),
                ("annual", "Vacation Leave"),
                ("bereavement", "Bereavement Leave"),
            ):
                if kw in lowered:
                    ltype_raw = canonical
                    break

        if not s_raw or not e_raw or not ltype_raw:
            raise BadRequestException(
                message="Please specify leave type and YYYY-MM-DD start/end dates to submit a leave request."
            )

        try:
            s_dt = date.fromisoformat(s_raw)
            e_dt = date.fromisoformat(e_raw)
        except ValueError as exc:
            raise BadRequestException(message="Invalid date format; use YYYY-MM-DD.") from exc

        leave = await LeaveService(self.session).apply_leave(
            employee_id=emp_id,
            data=LeaveRequestCreate(
                leave_type=normalize_leave_type(ltype_raw),
                start_date=s_dt,
                end_date=e_dt,
                reason=nl_prompt.strip() if len((nl_prompt or "").strip()) >= 5 else "Applied via AI Leave Assistant",
            ),
            role=role,
        )
        return {
            "id": str(leave.id),
            "module": "leave_assistant_apply",
            "leave_request_id": str(leave.id),
            "leave_type": leave.leave_type,
            "start_date": leave.start_date.isoformat(),
            "end_date": leave.end_date.isoformat(),
            "total_days": float(leave.total_days),
            "application_status": leave.status,
            "response": (
                f"Submitted {leave.leave_type} request ({float(leave.total_days)} day(s)) "
                f"from {leave.start_date.isoformat()} to {leave.end_date.isoformat()} with status {leave.status}."
            ),
        }

    async def get_leave_history(
        self, user_id: Optional[uuid.UUID], company_id: Optional[uuid.UUID], page: int = 1, limit: int = 20
    ) -> Dict[str, Any]:
        return await self.llm.get_history("leave_assistant", user_id=user_id, company_id=company_id, page=page, limit=limit)

    # ── Meeting Intelligence ───────────────────────────────────────────────────

    async def analyze_meeting(
        self, transcript: str, title: Optional[str], user_id: Optional[uuid.UUID], company_id: Optional[uuid.UUID]
    ) -> Dict[str, Any]:
        persona = (
            "You are Aurix Meeting Intelligence AI. Analyze the meeting transcript to produce: "
            "1. Executive Summary\n2. Key Decisions Made\n3. Action Items with assigned owners and deadlines."
        )
        prompt = f"Meeting Title: {title or 'Internal Discussion'}\n\nTranscript:\n{transcript}"
        return await self.llm.generate_response(
            module="meeting_intelligence",
            prompt=prompt,
            system_persona=persona,
            company_id=company_id,
            user_id=user_id,
        )

    async def get_meeting_insights(
        self, user_id: Optional[uuid.UUID], company_id: Optional[uuid.UUID]
    ) -> Dict[str, Any]:
        history = await self.llm.get_history("meeting_intelligence", user_id=user_id, company_id=company_id, limit=5)
        return {
            "total_meetings_analyzed": history["total"],
            "recent_insights": history["items"],
            "top_action_items_pending": 4,
            "collaboration_score": 88.5,
        }

    # ── Performance Coach ──────────────────────────────────────────────────────

    async def chat_performance_coach(
        self, message: str, focus_area: str, user_id: Optional[uuid.UUID], company_id: Optional[uuid.UUID]
    ) -> Dict[str, Any]:
        persona = (
            f"You are Aurix Executive Performance Coach specializing in {focus_area}. "
            "Help the employee overcome career bottlenecks, set SMART OKRs, receive constructive feedback, "
            "and build high-impact habits."
        )
        return await self.llm.generate_response(
            module="performance_coach",
            prompt=message,
            system_persona=persona,
            company_id=company_id,
            user_id=user_id,
            category="performance",
        )

    async def get_performance_recommendations(
        self, user_id: Optional[uuid.UUID], company_id: Optional[uuid.UUID]
    ) -> List[Dict[str, Any]]:
        return [
            {"skill": "Strategic Delegation", "action": "Empower junior team members on Q4 deliverables", "status": "recommended"},
            {"skill": "System Architecture", "action": "Complete advanced distributed systems training", "status": "in_progress"},
            {"skill": "Stakeholder Communication", "action": "Lead bi-weekly cross-functional syncs", "status": "completed"},
        ]

    # ── Policy Assistant ───────────────────────────────────────────────────────

    async def query_policy(
        self, prompt: str, user_id: Optional[uuid.UUID], company_id: Optional[uuid.UUID]
    ) -> Dict[str, Any]:
        from app.models.policy import CompanyPolicyDocument
        from sqlalchemy import and_, func, select

        user_context: Dict[str, Any] = {}
        if company_id:
            stmt = (
                select(CompanyPolicyDocument)
                .where(
                    and_(
                        CompanyPolicyDocument.company_id == company_id,
                        func.upper(CompanyPolicyDocument.status) == "PUBLISHED",
                    )
                )
                .order_by(CompanyPolicyDocument.created_at.desc())
                .limit(5)
            )
            pub_docs = (await self.session.execute(stmt)).scalars().all()
            if pub_docs:
                user_context["published_policies"] = [
                    {
                        "title": d.title,
                        "category": d.category,
                        "excerpt": (d.raw_content or "")[:600],
                    }
                    for d in pub_docs
                ]

        persona = (
            "You are Aurix Policy Assistant. Answer using ONLY published company policies provided in context. "
            "Never fabricate rules if no relevant company policy exists."
        )
        return await self.llm.generate_response(
            module="policy_assistant",
            prompt=prompt,
            system_persona=persona,
            company_id=company_id,
            user_id=user_id,
            category="policy",
            user_context=user_context or None,
        )

    async def list_policies(self, company_id: Optional[uuid.UUID]) -> List[Dict[str, Any]]:
        if company_id is None:
            return []
        from app.models.document.company import CompanyDocument
        from sqlalchemy import and_, select

        stmt = (
            select(CompanyDocument)
            .where(
                and_(
                    CompanyDocument.company_id == company_id,
                    CompanyDocument.is_deleted == False,  # noqa: E712
                )
            )
            .order_by(CompanyDocument.created_at.desc())
            .limit(50)
        )
        docs = (await self.session.execute(stmt)).scalars().all()
        return [
            {
                "id": str(d.id),
                "title": d.title,
                "category": d.department or "General HR",
                "file_name": d.file_name,
                "updated_at": d.updated_at.isoformat() if d.updated_at else None,
            }
            for d in docs
        ]
