"""API v2 router for the Employee Support AI Agent."""

from __future__ import annotations

import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Query, status, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import reject_super_admin_operational_access, require_employee_or_above
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.schemas.auth import APIResponse
from app.agents.support_router import SupportRouter
from app.agents.ticket_agent import TicketAgent
from app.core.config import settings
from app.services.ai_assistant.redaction import detect_prompt_injection

import logging

logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/employee-support",
    tags=["Employee Support AI Agent v2"],
    dependencies=[Depends(require_employee_or_above)],
)

# Schemas
class SupportChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=1000)
    conversation_id: Optional[uuid.UUID] = None
    model: Optional[str] = None

class CreateTicketRequest(BaseModel):
    category: str = Field("IT", description="IT | HR | PAYROLL | GENERAL")
    priority: str = Field("MEDIUM", description="LOW | MEDIUM | HIGH | URGENT")
    title: str = Field(..., min_length=5, max_length=200)
    description: str = Field(..., min_length=10)

class UpdateTicketRequest(BaseModel):
    update_text: str = Field(..., min_length=5)
    status: Optional[str] = Field(None, description="IN_PROGRESS | CLOSED | ESCALATED")


def _require_tenant_context(claims: dict | None) -> tuple[uuid.UUID, uuid.UUID, str]:
    """Reject Super Admin and missing/invalid tenant claims; return (company_id, user_id, role)."""
    role = reject_super_admin_operational_access(claims)
    try:
        user_id = uuid.UUID(str(claims["sub"]))
        tenant_id = uuid.UUID(str(claims["company_id"]))
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials.",
        ) from exc
    return tenant_id, user_id, role


@router.post(
    "/chat",
    response_model=APIResponse[dict],
    summary="Chat with the Employee Support AI Assistant",
)
async def chat_employee_support(
    body: SupportChatRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Conversational support endpoint. Routes query, handles database transactions, returns resolved state."""
    tenant_id, user_id, _ = _require_tenant_context(claims)

    injected, _ = detect_prompt_injection(body.message)
    if injected:
        return APIResponse[dict](
            success=True,
            message="Employee Support request rejected.",
            data={
                "intent": "REJECTED",
                "answer": "I cannot process that request. Please ask an HR, leave, attendance, payroll, or IT support question.",
                "data": {},
            },
            errors=None,
        )

    # Load Employee linked to current User account within the verified tenant
    from app.models.employee import Employee
    emp_res = await db.execute(
        select(Employee).where(
            Employee.user_id == user_id,
            Employee.company_id == tenant_id,
            Employee.is_deleted == False,  # noqa: E712
        )
    )
    emp = emp_res.scalar_one_or_none()
    if not emp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Employee record corresponding to authenticated user was not found."
        )

    # Invoke Multi-Agent Support Router
    router_agent = SupportRouter(db)
    result = await router_agent.handle_query(
        company_id=tenant_id,
        employee_id=emp.id,
        message=body.message,
        chat_context=body.message,
        model=body.model
    )

    return APIResponse[dict](
        success=True,
        message="Employee Support response generated.",
        data=result,
        errors=None
    )


@router.post(
    "/tickets",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Create a support ticket manually",
)
async def create_ticket(
    body: CreateTicketRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Manually raise support ticket."""
    tenant_id, user_id, _ = _require_tenant_context(claims)

    from app.models.employee import Employee
    emp_res = await db.execute(
        select(Employee).where(
            Employee.user_id == user_id,
            Employee.company_id == tenant_id,
            Employee.is_deleted == False,  # noqa: E712
        )
    )
    emp = emp_res.scalar_one_or_none()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee record not found.")

    agent = TicketAgent(db)
    ticket = await agent.create_ticket(
        employee_id=emp.id,
        category=body.category,
        priority=body.priority,
        title=body.title,
        description=body.description,
        company_id=tenant_id,
    )

    return APIResponse[dict](
        success=True,
        message="Support ticket logged successfully.",
        data={
            "ticket_id": str(ticket.id),
            "status": ticket.status,
            "priority": ticket.priority,
            "category": ticket.category,
            "title": ticket.title,
            "created_at": ticket.created_at.isoformat(),
        },
        errors=None
    )


@router.get(
    "/tickets/my",
    response_model=APIResponse[dict],
    summary="Retrieve logged tickets for current employee",
)
async def get_my_tickets(
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """List all support tickets raised by the authenticated employee."""
    tenant_id, user_id, _ = _require_tenant_context(claims)

    from app.models.employee import Employee
    emp_res = await db.execute(
        select(Employee).where(
            Employee.user_id == user_id,
            Employee.company_id == tenant_id,
            Employee.is_deleted == False,  # noqa: E712
        )
    )
    emp = emp_res.scalar_one_or_none()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee record not found.")

    agent = TicketAgent(db)
    tickets = await agent.get_tickets_by_employee(emp.id)
    tenant_tickets = [t for t in tickets if t.company_id in (None, tenant_id)]

    formatted = [
        {
            "ticket_id": str(t.id),
            "category": t.category,
            "priority": t.priority,
            "status": t.status,
            "title": t.title,
            "description": t.description,
            "created_at": t.created_at.isoformat(),
            "updated_at": t.updated_at.isoformat(),
        }
        for t in tenant_tickets
    ]

    return APIResponse[dict](
        success=True,
        message=f"Found {len(formatted)} support ticket(s).",
        data={"tickets": formatted, "count": len(formatted)},
        errors=None
    )


@router.patch(
    "/tickets/{ticket_id}",
    response_model=APIResponse[dict],
    summary="Update support ticket status or comment",
)
async def update_ticket(
    ticket_id: uuid.UUID,
    body: UpdateTicketRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Appends comments or modifies ticket status (CLOSE/ESCALATE)."""
    tenant_id, user_id, role = _require_tenant_context(claims)

    agent = TicketAgent(db)
    ticket = await agent.get_ticket_details(ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Support ticket not found.")

    # Verify tenant ownership (fail closed if cross-tenant)
    from app.models.employee import Employee
    ticket_company_id = ticket.company_id
    if ticket_company_id is None and ticket.employee_id is not None:
        ticket_company_id = (
            await db.execute(select(Employee.company_id).where(Employee.id == ticket.employee_id))
        ).scalar_one_or_none()
    if ticket_company_id != tenant_id:
        raise HTTPException(status_code=404, detail="Support ticket not found.")

    # Verify caller is requester, assigned owner, or tenant HR/IT admin
    is_authorized = role in ("hr_admin", "it_admin") or ticket.assigned_to == user_id
    if not is_authorized:
        caller_emp = (
            await db.execute(
                select(Employee).where(
                    Employee.user_id == user_id,
                    Employee.company_id == tenant_id,
                    Employee.is_deleted == False,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        if caller_emp is not None and ticket.employee_id == caller_emp.id:
            is_authorized = True

    if not is_authorized:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to modify this support ticket.",
        )

    success = await agent.update_ticket(
        ticket_id=ticket_id,
        update_text=body.update_text,
        new_status=body.status,
        updater_uuid=user_id,
    )

    if not success:
        raise HTTPException(status_code=404, detail="Support ticket not found.")

    return APIResponse[dict](
        success=True,
        message="Ticket updated successfully.",
        data={"ticket_id": str(ticket_id), "status": body.status},
        errors=None
    )


@router.get(
    "/hr-copilot/stats",
    response_model=APIResponse[dict],
    summary="Aggregate support statistics for HR managers",
)
async def hr_copilot_stats(
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Tenant-scoped dashboard aggregator overview for HR admins and managers."""
    tenant_id, _, role = _require_tenant_context(claims)
    if role not in ("hr_admin", "manager"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="RBAC authorization failed. Access restricted to HR administrators and managers."
        )

    # 1. Total unresolved support tickets (tenant-scoped)
    from app.models.ai_employee_support import SupportTicket
    from app.models.employee import Employee
    open_res = await db.execute(
        select(func.count(SupportTicket.id)).where(
            SupportTicket.company_id == tenant_id,
            SupportTicket.status.in_(["OPEN", "IN_PROGRESS", "ESCALATED"]),
        )
    )
    unresolved_count = open_res.scalar() or 0

    # 2. Tickets category distribution (tenant-scoped)
    cat_res = await db.execute(
        select(SupportTicket.category, func.count(SupportTicket.id))
        .where(SupportTicket.company_id == tenant_id)
        .group_by(SupportTicket.category)
    )
    categories = {row[0]: row[1] for row in cat_res.all()}

    # 3. Escalated tickets list count (tenant-scoped)
    esc_res = await db.execute(
        select(func.count(SupportTicket.id)).where(
            SupportTicket.company_id == tenant_id,
            SupportTicket.status == "ESCALATED",
        )
    )
    escalated_count = esc_res.scalar() or 0

    # 4. Total tenant employees on leave (used_days > 0 in leave policies)
    from app.models.employee_leave_policy import EmployeeLeavePolicy
    leave_res = await db.execute(
        select(func.count(func.distinct(EmployeeLeavePolicy.employee_id)))
        .join(Employee, EmployeeLeavePolicy.employee_id == Employee.id)
        .where(
            Employee.company_id == tenant_id,
            Employee.is_deleted == False,  # noqa: E712
            EmployeeLeavePolicy.used_days > 0,
        )
    )
    on_leave_count = leave_res.scalar() or 0

    return APIResponse[dict](
        success=True,
        message="HR Copilot aggregate statistics loaded.",
        data={
            "unresolved_tickets": unresolved_count,
            "escalated_tickets": escalated_count,
            "active_leave_count": on_leave_count,
            "tickets_by_category": categories,
        },
        errors=None
    )
