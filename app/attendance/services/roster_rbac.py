"""Centralized permission-based RBAC & tenant/team scope enforcement for Roster Management (R16, R17, R18)."""

from __future__ import annotations

import logging
import uuid
from typing import Annotated, Any, Callable, Optional

from fastapi import Depends, status
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException
from app.core.rbac import (
    normalize_operational_role,
    reject_super_admin_operational_access,
)
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.company import Branch, Company
from app.models.department import Department
from app.models.employee import Employee
from app.models.user.role import RoleEnum

logger = logging.getLogger(__name__)

# Canonical granular Roster permission identifiers
ROSTER_POLICY_MANAGE = "roster:policy.manage"
ROSTER_PERMISSIONS_MANAGE = "roster:permissions.manage"
ROSTER_SHIFT_READ = "roster:shift.read"
ROSTER_SHIFT_MANAGE = "roster:shift.manage"
ROSTER_SHIFT_DELETE = "roster:shift.delete"
ROSTER_PLAN_READ = "roster:plan.read"
ROSTER_PLAN_CREATE = "roster:plan.create"
ROSTER_PLAN_SUBMIT = "roster:plan.submit"
ROSTER_PLAN_APPROVE = "roster:plan.approve"
ROSTER_PLAN_PUBLISH = "roster:plan.publish"
ROSTER_PLAN_LOCK = "roster:plan.lock"
ROSTER_PLAN_UNLOCK = "roster:plan.unlock"
ROSTER_PLAN_REVISE = "roster:plan.revise"
ROSTER_PLAN_ARCHIVE = "roster:plan.archive"
ROSTER_ENTRY_WRITE = "roster:entry.write"
ROSTER_ENTRY_BULK = "roster:entry.bulk"
ROSTER_ENTRY_APPROVE = "roster:entry.approve"
ROSTER_SWAP_SELF = "roster:swap.self"
ROSTER_SWAP_APPROVE = "roster:swap.approve"
ROSTER_CHANGE_SELF = "roster:change_request.self"
ROSTER_CHANGE_APPROVE = "roster:change_request.approve"
ROSTER_ROTATION_MANAGE = "roster:rotation.manage"
ROSTER_TEMPLATE_MANAGE = "roster:template.manage"
ROSTER_STAFFING_MANAGE = "roster:staffing.manage"
ROSTER_WEEKLY_OFF_MANAGE = "roster:weekly_off.manage"
ROSTER_DASHBOARD_READ = "roster:dashboard.read"
ROSTER_AUDIT_READ = "roster:audit.read"
ROSTER_EXPORT = "roster:export"
ROSTER_SCHEDULE_SELF = "roster:schedule.self"

ALL_ROSTER_PERMISSIONS: tuple[str, ...] = (
    ROSTER_POLICY_MANAGE,
    ROSTER_PERMISSIONS_MANAGE,
    ROSTER_SHIFT_READ,
    ROSTER_SHIFT_MANAGE,
    ROSTER_SHIFT_DELETE,
    ROSTER_PLAN_READ,
    ROSTER_PLAN_CREATE,
    ROSTER_PLAN_SUBMIT,
    ROSTER_PLAN_APPROVE,
    ROSTER_PLAN_PUBLISH,
    ROSTER_PLAN_LOCK,
    ROSTER_PLAN_UNLOCK,
    ROSTER_PLAN_REVISE,
    ROSTER_PLAN_ARCHIVE,
    ROSTER_ENTRY_WRITE,
    ROSTER_ENTRY_BULK,
    ROSTER_ENTRY_APPROVE,
    ROSTER_SWAP_SELF,
    ROSTER_SWAP_APPROVE,
    ROSTER_CHANGE_SELF,
    ROSTER_CHANGE_APPROVE,
    ROSTER_ROTATION_MANAGE,
    ROSTER_TEMPLATE_MANAGE,
    ROSTER_STAFFING_MANAGE,
    ROSTER_WEEKLY_OFF_MANAGE,
    ROSTER_DASHBOARD_READ,
    ROSTER_AUDIT_READ,
    ROSTER_EXPORT,
    ROSTER_SCHEDULE_SELF,
)

_ORG_OWNER_PERMISSIONS = frozenset(ALL_ROSTER_PERMISSIONS)

_HR_ADMIN_PERMISSIONS = frozenset(
    {
        ROSTER_SHIFT_READ,
        ROSTER_SHIFT_MANAGE,
        ROSTER_SHIFT_DELETE,
        ROSTER_PLAN_READ,
        ROSTER_PLAN_CREATE,
        ROSTER_PLAN_SUBMIT,
        ROSTER_PLAN_APPROVE,
        ROSTER_PLAN_PUBLISH,
        ROSTER_PLAN_LOCK,
        ROSTER_PLAN_REVISE,
        ROSTER_PLAN_ARCHIVE,
        ROSTER_ENTRY_WRITE,
        ROSTER_ENTRY_BULK,
        ROSTER_ENTRY_APPROVE,
        ROSTER_SWAP_SELF,
        ROSTER_SWAP_APPROVE,
        ROSTER_CHANGE_SELF,
        ROSTER_CHANGE_APPROVE,
        ROSTER_ROTATION_MANAGE,
        ROSTER_TEMPLATE_MANAGE,
        ROSTER_STAFFING_MANAGE,
        ROSTER_WEEKLY_OFF_MANAGE,
        ROSTER_DASHBOARD_READ,
        ROSTER_AUDIT_READ,
        ROSTER_EXPORT,
        ROSTER_SCHEDULE_SELF,
    }
)

_MANAGER_PERMISSIONS = frozenset(
    {
        ROSTER_SHIFT_READ,
        ROSTER_PLAN_READ,
        ROSTER_PLAN_CREATE,
        ROSTER_PLAN_SUBMIT,
        ROSTER_ENTRY_WRITE,
        ROSTER_ENTRY_BULK,
        ROSTER_ENTRY_APPROVE,
        ROSTER_SWAP_SELF,
        ROSTER_SWAP_APPROVE,
        ROSTER_CHANGE_SELF,
        ROSTER_CHANGE_APPROVE,
        ROSTER_WEEKLY_OFF_MANAGE,
        ROSTER_DASHBOARD_READ,
        ROSTER_SCHEDULE_SELF,
    }
)

_EXECUTIVE_READ_PERMISSIONS = frozenset(
    {
        ROSTER_SHIFT_READ,
        ROSTER_PLAN_READ,
        ROSTER_DASHBOARD_READ,
        ROSTER_AUDIT_READ,
        ROSTER_SCHEDULE_SELF,
    }
)

_EMPLOYEE_PERMISSIONS = frozenset(
    {
        ROSTER_SHIFT_READ,
        ROSTER_SWAP_SELF,
        ROSTER_CHANGE_SELF,
        ROSTER_SCHEDULE_SELF,
    }
)

_EMPTY_PERMISSIONS: frozenset[str] = frozenset()

ROLE_DEFAULT_ROSTER_PERMISSIONS: dict[str, frozenset[str]] = {
    RoleEnum.ORG_OWNER.value: _ORG_OWNER_PERMISSIONS,
    "organization_owner": _ORG_OWNER_PERMISSIONS,
    "owner": _ORG_OWNER_PERMISSIONS,
    RoleEnum.COMPANY_ADMIN.value: _ORG_OWNER_PERMISSIONS,
    RoleEnum.HR_ADMIN.value: _HR_ADMIN_PERMISSIONS,
    "admin": _HR_ADMIN_PERMISSIONS,
    "hr_manager": _HR_ADMIN_PERMISSIONS,
    RoleEnum.PAYROLL_ADMIN.value: frozenset({ROSTER_SHIFT_READ, ROSTER_PLAN_READ, ROSTER_DASHBOARD_READ, ROSTER_SCHEDULE_SELF}),
    RoleEnum.FINANCE_ADMIN.value: frozenset({ROSTER_SHIFT_READ, ROSTER_PLAN_READ, ROSTER_SCHEDULE_SELF}),
    RoleEnum.IT_ADMIN.value: _HR_ADMIN_PERMISSIONS,
    RoleEnum.MANAGER.value: _MANAGER_PERMISSIONS,
    RoleEnum.EXECUTIVE.value: _EXECUTIVE_READ_PERMISSIONS,
    RoleEnum.EMPLOYEE.value: _EMPLOYEE_PERMISSIONS,
    RoleEnum.INTERN.value: _EMPLOYEE_PERMISSIONS,
    RoleEnum.SUPER_ADMIN.value: _EMPTY_PERMISSIONS,
}

_ORG_ADMIN_RAW_ROLES = frozenset({"org_owner", "organization_owner", "owner", "company_admin", "ceo"})
_TENANT_HR_ROLES = frozenset({"hr_admin", "hr", "hr_manager", "admin", "chro", "it_admin"})


def canonical_roster_role(claims: dict | None) -> str:
    """Resolve raw role string distinguishing Org Owner from HR Admin while normalizing Super Admin."""
    if not isinstance(claims, dict):
        return ""
    raw = str(claims.get("role") or "").strip().lower()
    if not raw:
        return ""
    norm = normalize_operational_role(claims)
    if norm == RoleEnum.SUPER_ADMIN.value:
        return RoleEnum.SUPER_ADMIN.value
    if raw in _ORG_ADMIN_RAW_ROLES or norm == RoleEnum.ORG_OWNER.value:
        return RoleEnum.ORG_OWNER.value
    if raw in _TENANT_HR_ROLES or norm in {RoleEnum.HR_ADMIN.value, RoleEnum.IT_ADMIN.value}:
        return norm or RoleEnum.HR_ADMIN.value
    return norm or raw


def extract_verified_tenant_context(claims: dict | None) -> tuple[uuid.UUID, uuid.UUID, str]:
    """Fail-closed validation returning (user_id, company_id, canonical_role). Never permits Super Admin."""
    reject_super_admin_operational_access(claims)
    role = canonical_roster_role(claims)
    if role == RoleEnum.SUPER_ADMIN.value:
        raise AppException(
            message="Super Admin is prohibited from tenant roster operations.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    sub = claims.get("sub") if isinstance(claims, dict) else None
    cid = claims.get("company_id") if isinstance(claims, dict) else None
    if not sub or not cid:
        raise AppException(
            message="Authenticated tenant user and organization context are required.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    try:
        uid = uuid.UUID(str(sub))
        co_id = uuid.UUID(str(cid))
    except (ValueError, TypeError) as exc:
        raise AppException(
            message="Invalid user or organization identifier in claims.",
            status_code=status.HTTP_403_FORBIDDEN,
        ) from exc
    return uid, co_id, role


async def resolve_effective_permissions(
    claims: dict,
    db: Optional[AsyncSession] = None,
) -> set[str]:
    """Resolve effective roster permissions from role defaults plus org_owner-managed overrides."""
    _, company_id, role = extract_verified_tenant_context(claims)
    if role == RoleEnum.SUPER_ADMIN.value:
        return set()

    effective = set(ROLE_DEFAULT_ROSTER_PERMISSIONS.get(role, set()))
    # Include explicit JWT permission claims ONLY if non-super_admin and explicitly roster:* scoped
    raw_claim_perms = claims.get("permissions")
    if isinstance(raw_claim_perms, (list, tuple, set)):
        for item in raw_claim_perms:
            p = str(item or "").strip().lower()
            if p.startswith("roster:"):
                effective.add(p)

    # Apply organization-level custom grants/revocations stored on Company.hr_settings["roster_role_permissions"]
    if db is not None and role != RoleEnum.ORG_OWNER.value:
        try:
            comp = (
                await db.execute(select(Company.hr_settings).where(Company.id == company_id))
            ).scalar_one_or_none()
            if isinstance(comp, dict):
                overrides = comp.get("roster_role_permissions") or {}
                role_cfg = overrides.get(role) or {}
                for granted in role_cfg.get("grant") or ():
                    perm = str(granted or "").strip().lower()
                    if perm in ALL_ROSTER_PERMISSIONS:
                        effective.add(perm)
                for revoked in role_cfg.get("revoke") or ():
                    perm = str(revoked or "").strip().lower()
                    effective.discard(perm)
        except Exception as exc:
            logger.debug("Roster permission override lookup skipped cleanly: %s", exc)

    return effective


def require_roster_permission(*required_permissions: str) -> Callable[..., Any]:
    """Dependency enforcing Super Admin block, valid tenant UUID, and at least one required permission."""
    req_set = {p.strip().lower() for p in required_permissions if p}

    async def _dependency(
        claims: Annotated[dict, Depends(get_current_user_claims)],
        db: Annotated[AsyncSession, Depends(get_db_session)],
    ) -> dict:
        _, _, role = extract_verified_tenant_context(claims)
        perms = await resolve_effective_permissions(claims, db=db)
        if not req_set or (perms & req_set):
            return claims
        logger.warning(
            "Roster RBAC denied | role=%s | required=%s | sub=%s",
            role,
            sorted(req_set),
            claims.get("sub"),
        )
        raise AppException(
            message=f"Access denied. Required permission: {' or '.join(sorted(req_set))}.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    return _dependency


def is_org_wide_roster_operator(claims: dict) -> bool:
    """Return True for tenant-wide operators (Org Owner / HR Admin / IT Admin), False for Manager/Employee."""
    role = canonical_roster_role(claims)
    return role in {RoleEnum.ORG_OWNER.value, RoleEnum.HR_ADMIN.value, RoleEnum.IT_ADMIN.value}


async def get_authorized_manager_employee_ids(
    db: AsyncSession,
    company_id: uuid.UUID,
    manager_user_id: uuid.UUID,
) -> Optional[set[uuid.UUID]]:
    """Return authorized direct/department/branch employee UUIDs for a Manager. None if no team."""
    mgr_emp_id = (
        await db.execute(
            select(Employee.id).where(
                Employee.user_id == manager_user_id,
                Employee.company_id == company_id,
                Employee.is_deleted == False,  # noqa: E712
            )
        )
    ).scalar_one_or_none()

    dept_ids = set(
        (
            await db.execute(
                select(Department.id).where(
                    Department.company_id == company_id,
                    Department.manager_id == manager_user_id,
                    Department.is_deleted == False,  # noqa: E712
                )
            )
        ).scalars().all()
    )
    branch_ids: set[uuid.UUID] = set()
    if mgr_emp_id is not None:
        branch_ids = set(
            (
                await db.execute(
                    select(Branch.id).where(
                        Branch.company_id == company_id,
                        Branch.branch_manager_id == mgr_emp_id,
                        Branch.is_active == True,  # noqa: E712
                    )
                )
            ).scalars().all()
        )

    conds = []
    if mgr_emp_id is not None:
        conds.append(Employee.reporting_manager_id == mgr_emp_id)
        conds.append(Employee.manager_id == mgr_emp_id)
    if dept_ids:
        conds.append(Employee.department_id.in_(list(dept_ids)))
    if branch_ids:
        conds.append(Employee.branch_id.in_(list(branch_ids)))

    if not conds:
        return set()

    emp_ids = set(
        (
            await db.execute(
                select(Employee.id).where(
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,  # noqa: E712
                    or_(*conds),
                )
            )
        ).scalars().all()
    )
    return emp_ids


async def assert_manager_team_scope(
    db: AsyncSession,
    company_id: uuid.UUID,
    claims: dict,
    employee_id: uuid.UUID,
    *,
    allow_self: bool = False,
) -> None:
    """Enforce Manager team scope cleanly across all roster operations (R17)."""
    role = canonical_roster_role(claims)
    if role == RoleEnum.SUPER_ADMIN.value:
        raise AppException(message="Super Admin is prohibited from tenant roster operations.", status_code=403)
    if is_org_wide_roster_operator(claims):
        return
    user_id = uuid.UUID(str(claims["sub"]))
    if role == RoleEnum.MANAGER.value:
        team_ids = await get_authorized_manager_employee_ids(db, company_id, user_id)
        if employee_id in team_ids:
            return
        if allow_self:
            self_id = (
                await db.execute(
                    select(Employee.id).where(
                        Employee.user_id == user_id,
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,  # noqa: E712
                    )
                )
            ).scalar_one_or_none()
            if self_id == employee_id:
                return
        raise AppException(
            message="Managers may only schedule or approve team members within their authorized reporting scope.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    # Employee or other non-admin roles: self-only when allow_self=True
    if allow_self:
        self_id = (
            await db.execute(
                select(Employee.id).where(
                    Employee.user_id == user_id,
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        if self_id == employee_id:
            return
    raise AppException(
        message="Access denied for the requested employee roster record.",
        status_code=status.HTTP_403_FORBIDDEN,
    )
