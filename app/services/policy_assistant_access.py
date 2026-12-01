"""Centralized RBAC, tenant isolation, and audience filtering for AI Policy Assistant."""

import logging
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Annotated, Any, Optional, Set

from fastapi import Depends, HTTPException, Query, status
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.employee import Employee
from app.models.policy import CompanyPolicyDocument
from app.services.policy_service import PolicyGovernanceService

logger = logging.getLogger(__name__)

POLICY_ADMIN_ROLES: Set[str] = {
    "hr_admin",
    "company_admin",
    "admin",
    "hr_manager",
    "executive",
}
POLICY_READER_ROLES: Set[str] = {
    "manager",
    "employee",
    "intern",
    "it_admin",
    "recruiter",
}
ALLOWED_POLICY_ROLES: Set[str] = POLICY_ADMIN_ROLES | POLICY_READER_ROLES


@dataclass
class PolicyAssistantContext:
    """Authenticated caller context & authorization scope for Policy Assistant APIs."""

    company_id: uuid.UUID
    user_id: uuid.UUID
    role: str
    is_admin: bool
    employee: Optional[Any] = None

    @property
    def employee_id(self) -> Optional[uuid.UUID]:
        return getattr(self.employee, "id", None) if self.employee else None

    def can_view_document(self, doc: CompanyPolicyDocument, *, allow_unpublished_for_admin: bool = True) -> bool:
        """Return True iff caller is authorized by tenant, status, and audience targeting."""
        if doc.company_id != self.company_id:
            return False

        status_upper = (doc.status or "").upper()
        if self.is_admin:
            if allow_unpublished_for_admin:
                return True
            return status_upper == "PUBLISHED"

        if status_upper != "PUBLISHED":
            return False

        # When audience restrictions are set, require matching employee profile
        has_restrictions = any([
            bool(doc.target_branch_ids),
            bool(doc.target_departments),
            bool(doc.target_roles),
            bool(doc.target_employment_types),
        ])
        if not has_restrictions:
            return True

        emp_proxy = self.employee or SimpleNamespace(
            branch_id=None,
            branch=None,
            department_id=None,
            department=None,
            employment_type=None,
            user=SimpleNamespace(role=self.role),
        )
        return PolicyGovernanceService.employee_matches(doc, emp_proxy)


async def _load_non_pii_employee(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    company_id: uuid.UUID,
    role: str,
) -> Optional[Any]:
    """Load non-PII employee scope attributes without decrypting PII fields."""
    cols = [
        Employee.id,
        Employee.company_id,
        Employee.user_id,
        Employee.department,
        Employee.branch,
        Employee.branch_id,
        Employee.employment_type,
        Employee.is_deleted,
    ]
    if hasattr(Employee, "department_id"):
        cols.append(getattr(Employee, "department_id"))

    stmt = (
        select(Employee)
        .options(load_only(*cols))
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
    if not emp:
        return None
    return SimpleNamespace(
        id=emp.id,
        company_id=emp.company_id,
        user_id=emp.user_id,
        department=emp.department,
        department_id=getattr(emp, "department_id", None),
        branch=emp.branch,
        branch_id=emp.branch_id,
        employment_type=emp.employment_type,
        user=SimpleNamespace(role=role),
    )


async def require_policy_assistant_access(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    company_id_query: Optional[uuid.UUID] = Query(None, alias="company_id"),
) -> PolicyAssistantContext:
    """Enforce authentication, tenant isolation, and role-based scope for Policy Assistant."""
    role = str((claims.get("role") if isinstance(claims, dict) else None) or "").strip().lower()
    if role == "super_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admin cannot access tenant internal policy documents.",
        )
    if role not in ALLOWED_POLICY_ROLES:
        logger.warning("Policy Assistant access denied for unrecognized role=%s", role)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access denied: Role '{role}' is not authorized to access Policy Assistant.",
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
            "Cross-tenant Policy Assistant access denied: token_company=%s query_company=%s role=%s",
            company_id,
            company_id_query,
            role,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: Cross-company policy access is forbidden.",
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

    emp_proxy = await _load_non_pii_employee(
        session,
        user_id=user_id,
        company_id=company_id,
        role=role,
    )
    return PolicyAssistantContext(
        company_id=company_id,
        user_id=user_id,
        role=role,
        is_admin=role in POLICY_ADMIN_ROLES,
        employee=emp_proxy,
    )


def require_policy_admin(ctx: PolicyAssistantContext) -> PolicyAssistantContext:
    """Ensure caller has HR Admin / Company Admin / Executive authorization to manage policies."""
    if not ctx.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: HR Admin or Company Admin privileges are required to manage policies.",
        )
    return ctx
