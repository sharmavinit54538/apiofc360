"""Centralized RBAC and multi-tenant isolation guards for AI Leave Assistant."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Annotated, List, Optional, Set

from fastapi import Depends, HTTPException, Query, status
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.employee import Employee
from app.services.document_access import resolve_visible_employee_ids

logger = logging.getLogger(__name__)

COMPANY_LEAVE_ROLES: Set[str] = {
    "hr_admin",
    "company_admin",
    "admin",
    "hr_manager",
    "executive",
}
MANAGER_LEAVE_ROLES: Set[str] = {"manager"}
SELF_LEAVE_ROLES: Set[str] = {"employee", "intern"}
FORBIDDEN_LEAVE_ROLES: Set[str] = {"super_admin", "it_admin", "recruiter"}


@dataclass
class LeaveAssistantContext:
    """Authenticated caller context & authorization scope for Leave Assistant APIs."""

    company_id: uuid.UUID
    user_id: uuid.UUID
    role: str
    scope: str  # "company" | "team" | "self"
    employee_id: Optional[uuid.UUID] = None
    allowed_employee_ids: Optional[List[uuid.UUID]] = None

    @property
    def can_approve(self) -> bool:
        return self.scope in ("company", "team")

    @property
    def can_view_team(self) -> bool:
        return self.scope in ("company", "team")

    @property
    def is_hr_or_admin(self) -> bool:
        return self.scope == "company"


async def _find_employee_for_user(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    company_id: uuid.UUID,
) -> Optional[uuid.UUID]:
    """Fetch caller's active Employee UUID strictly within company_id without decrypting PII."""
    stmt = (
        select(Employee)
        .options(load_only(Employee.id))
        .where(
            and_(
                Employee.user_id == user_id,
                Employee.company_id == company_id,
                Employee.is_deleted == False,  # noqa: E712
            )
        )
        .limit(1)
    )
    emp = (await session.execute(stmt)).scalar_one_or_none()
    return emp.id if emp else None


async def require_leave_assistant_access(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    company_id_query: Optional[uuid.UUID] = Query(None, alias="company_id"),
) -> LeaveAssistantContext:
    """Enforce authentication, tenant isolation, and role-based scope for Leave Assistant."""
    role = str((claims.get("role") if isinstance(claims, dict) else None) or "").strip().lower()
    if role == "super_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admin cannot access tenant leave operations.",
        )

    allowed_all = COMPANY_LEAVE_ROLES | MANAGER_LEAVE_ROLES | SELF_LEAVE_ROLES
    if role in FORBIDDEN_LEAVE_ROLES or role not in allowed_all:
        logger.warning("Leave Assistant access denied for role=%s", role)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access denied: Role '{role}' is not authorized to access Leave Assistant.",
        )

    raw_cid = claims.get("company_id") if isinstance(claims, dict) else None
    if not raw_cid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is not associated with an active company context.",
        )
    try:
        company_id = uuid.UUID(str(raw_cid))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid company association in token claims.",
        ) from exc

    if company_id_query is not None and company_id_query != company_id:
        logger.warning(
            "Cross-tenant Leave Assistant access denied: token_company=%s query_company=%s role=%s",
            company_id,
            company_id_query,
            role,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: Cross-company leave access is forbidden.",
        )

    raw_uid = claims.get("sub") or claims.get("user_id") or claims.get("id")
    if not raw_uid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user identity.",
        )
    try:
        user_id = uuid.UUID(str(raw_uid))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user identifier.",
        ) from exc

    emp_id = await _find_employee_for_user(session, user_id=user_id, company_id=company_id)

    if role in COMPANY_LEAVE_ROLES:
        return LeaveAssistantContext(
            company_id=company_id,
            user_id=user_id,
            role=role,
            scope="company",
            employee_id=emp_id,
            allowed_employee_ids=None,
        )

    if role in MANAGER_LEAVE_ROLES:
        visible_ids = await resolve_visible_employee_ids(claims, session)
        if visible_ids is None:
            visible_ids = []
        scoped_ids = list(dict.fromkeys(([emp_id] if emp_id else []) + list(visible_ids)))
        if not scoped_ids:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Manager employee profile or reporting hierarchy not found.",
            )
        return LeaveAssistantContext(
            company_id=company_id,
            user_id=user_id,
            role=role,
            scope="team",
            employee_id=emp_id,
            allowed_employee_ids=scoped_ids,
        )

    # Employee self-service scope
    if not emp_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Active employee profile not found for this account.",
        )
    return LeaveAssistantContext(
        company_id=company_id,
        user_id=user_id,
        role=role,
        scope="self",
        employee_id=emp_id,
        allowed_employee_ids=[emp_id],
    )


def require_leave_manager_or_admin(ctx: LeaveAssistantContext) -> LeaveAssistantContext:
    """Ensure caller has HR Admin, Admin, Executive, or Manager team-level authorization."""
    if not ctx.can_view_team:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: Manager or HR Admin authorization required for team leave operations.",
        )
    return ctx
