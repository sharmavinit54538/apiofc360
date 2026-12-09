"""Attendance-only authorization scope; never interpret an empty scope as all employees.

Strict 4-role Attendance RBAC:
ONLY `employee`, `manager`, `hr_admin`, and `it_admin` are permitted in the Attendance module.
All other roles (`super_admin`, `organization_owner`, `org_owner`, `admin`, `company_admin`,
`executive`, `intern`, etc.) are explicitly denied with HTTP 403.
"""
import uuid
from typing import Annotated

from fastapi import Depends, HTTPException, status
from sqlalchemy import select, or_

from app.core.rbac import normalize_operational_role, reject_super_admin_operational_access
from app.middleware.auth import get_current_user_claims
from app.models.employee import Employee

ALLOWED_ATTENDANCE_ROLES = frozenset({"employee", "manager", "hr_admin", "it_admin"})
HR_ROLES = frozenset({"hr_admin"})


def require_attendance_role(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Enforce strict 4-role Attendance module access."""
    reject_super_admin_operational_access(claims)
    raw_role = str(claims.get("role") or "").strip().lower()
    role = normalize_operational_role(raw_role)
    # Explicitly reject aliases like admin, company_admin, org_owner, executive, etc.
    if raw_role not in ALLOWED_ATTENDANCE_ROLES and role not in ALLOWED_ATTENDANCE_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: role is not authorized for the Attendance module.",
        )
    if raw_role in {"admin", "company_admin", "org_owner", "organization_owner", "executive", "super_admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: role is not authorized for the Attendance module.",
        )
    return claims


def require_attendance_hr_admin(
    claims: Annotated[dict, Depends(require_attendance_role)],
) -> dict:
    """Require hr_admin role for company-wide attendance administration."""
    role = str(claims.get("role") or "").strip().lower()
    if role != "hr_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Organization attendance administration requires HR Admin authorization.",
        )
    return claims


def require_attendance_manager_or_hr(
    claims: Annotated[dict, Depends(require_attendance_role)],
) -> dict:
    """Require manager or hr_admin role for team/company attendance views."""
    role = str(claims.get("role") or "").strip().lower()
    if role not in {"manager", "hr_admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Team attendance access requires Manager or HR Admin authorization.",
        )
    return claims


def require_attendance_it_admin(
    claims: Annotated[dict, Depends(require_attendance_role)],
) -> dict:
    """Require it_admin role for technical attendance diagnostics."""
    role = str(claims.get("role") or "").strip().lower()
    if role != "it_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Technical attendance diagnostics require IT Admin authorization.",
        )
    return claims


async def attendance_scope(session, claims, *, organization_only=False):
    require_attendance_role(claims)
    role = str(claims.get("role") or "").strip().lower()
    cid = uuid.UUID(str(claims["company_id"]))
    if role in HR_ROLES:
        return None
    if organization_only:
        raise HTTPException(403, "Organization attendance administration requires HR authorization")
    uid = uuid.UUID(str(claims["sub"]))
    own = (await session.execute(select(Employee.id).where(
        Employee.company_id == cid, Employee.user_id == uid, Employee.is_deleted.is_(False)
    ))).scalar_one_or_none()
    if own is None:
        return []
    if role == "manager":
        rows = await session.execute(select(Employee.id).where(
            Employee.company_id == cid, Employee.is_deleted.is_(False),
            or_(Employee.manager_id == own, Employee.reporting_manager_id == own)))
        return list(rows.scalars().all())
    return [own]
