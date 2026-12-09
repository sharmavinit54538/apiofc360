"""Granular RBAC, permission resolution, and manager team-scope enforcement for Announcements."""

from __future__ import annotations

from dataclasses import dataclass, field
import uuid
from typing import Annotated, Any, Iterable

from fastapi import Depends, HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import normalize_operational_role, reject_super_admin_operational_access
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.company import Company
from app.models.department import Department
from app.models.employee import Employee
from app.models.manager import Manager
from app.models.security_setting import RolePermission, SecurityPermission, SecurityRole

ANNOUNCEMENT_PERMISSIONS: tuple[str, ...] = (
    "announcements.read",
    "announcements.create",
    "announcements.update",
    "announcements.publish",
    "announcements.schedule",
    "announcements.archive",
    "announcements.restore",
    "announcements.delete",
    "announcements.pin",
    "announcements.acknowledge",
    "announcements.analytics.read",
    "announcements.categories.manage",
)

ANNOUNCEMENT_PERMISSION_SET: frozenset[str] = frozenset(ANNOUNCEMENT_PERMISSIONS)
READ_ONLY_ANNOUNCEMENT_PERMISSIONS: frozenset[str] = frozenset(
    {"announcements.read", "announcements.acknowledge"}
)
MANAGER_TEAM_MANAGEMENT_PERMISSIONS: frozenset[str] = frozenset(
    {
        "announcements.read",
        "announcements.acknowledge",
        "announcements.create",
        "announcements.update",
        "announcements.publish",
        "announcements.schedule",
        "announcements.archive",
        "announcements.restore",
        "announcements.delete",
        "announcements.pin",
        "announcements.analytics.read",
    }
)
MANAGEMENT_PERMISSIONS: frozenset[str] = frozenset(
    p for p in ANNOUNCEMENT_PERMISSIONS if p not in {"announcements.read", "announcements.acknowledge"}
)

ORG_ADMIN_ANNOUNCEMENT_ROLES: frozenset[str] = frozenset(
    {"org_owner", "company_admin", "admin", "hr_admin", "hr_manager", "hr"}
)
FULL_MANAGEMENT_ANNOUNCEMENT_ROLES: frozenset[str] = frozenset(
    ORG_ADMIN_ANNOUNCEMENT_ROLES
    | {
        "it_admin",
        "it",
        "itadmin",
        "tech_admin",
        "system_admin",
        "sysadmin",
        "executive",
        "exec",
        "cxo",
        "ceo",
        "cto",
        "cfo",
        "coo",
        "cmo",
        "clo",
        "ciso",
        "cio",
        "chro",
        "vp",
        "manager",
        "mgr",
        "lead",
        "team_lead",
        "dept_manager",
    }
)
NON_DELEGATED_ENTERPRISE_ROLES: frozenset[str] = frozenset(
    {
        "finance_admin",
        "payroll_admin",
        "hr_business_partner",
        "hrbp",
        "legal_admin",
        "compliance_officer",
        "ethics_officer",
        "posh_officer",
        "recruiter",
        "employee",
        "intern",
    }
)


def _normalize_role_token(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    return text.replace("-", "_").replace(" ", "_")


def _expand_announcement_permission_codes(raw_codes: Iterable[Any] | None) -> set[str]:
    resolved: set[str] = set()
    if not raw_codes:
        return resolved
    for item in raw_codes:
        code = str(item or "").strip().lower()
        if not code:
            continue
        if code in {"announcements.*", "announcements:*"}:
            resolved.update(ANNOUNCEMENT_PERMISSION_SET)
        elif code in ANNOUNCEMENT_PERMISSION_SET:
            resolved.add(code)
    return resolved


def _parse_uuid(value: Any, detail: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail) from exc


@dataclass(slots=True)
class AnnouncementActor:
    """Authenticated tenant principal with resolved announcement permissions and profile scope."""

    user_id: uuid.UUID
    company_id: uuid.UUID
    raw_role: str
    operational_role: str
    permissions: frozenset[str]
    is_org_admin: bool
    team_scoped: bool
    employee: Employee | None = None
    manager: Manager | None = None
    team_employee_ids: frozenset[uuid.UUID] = field(default_factory=frozenset)
    team_user_ids: frozenset[uuid.UUID] = field(default_factory=frozenset)
    managed_department_ids: frozenset[uuid.UUID] = field(default_factory=frozenset)
    managed_department_names: frozenset[str] = field(default_factory=frozenset)

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions

    def require(self, permission: str) -> None:
        if permission not in self.permissions:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied. Missing required announcement permission '{permission}'.",
            )

    @property
    def employee_id(self) -> uuid.UUID | None:
        return self.employee.id if self.employee else None

    @property
    def manager_id(self) -> uuid.UUID | None:
        return self.manager.id if self.manager else None

    @property
    def department(self) -> str | None:
        if self.employee and self.employee.department:
            return self.employee.department
        if self.manager and self.manager.department:
            return self.manager.department
        return None

    @property
    def department_id(self) -> uuid.UUID | None:
        if self.employee and self.employee.department_id:
            return self.employee.department_id
        if self.manager and self.manager.department_id:
            return self.manager.department_id
        return None

    @property
    def branch(self) -> str | None:
        if self.employee and self.employee.branch:
            return self.employee.branch
        if self.manager and self.manager.branch:
            return self.manager.branch
        return None

    @property
    def branch_id(self) -> uuid.UUID | None:
        if self.employee and self.employee.branch_id:
            return self.employee.branch_id
        return None

    @property
    def work_location(self) -> str | None:
        if self.employee and self.employee.work_location:
            return self.employee.work_location
        if self.manager and self.manager.work_location:
            return self.manager.work_location
        return None

    @property
    def designation(self) -> str | None:
        if self.employee and self.employee.designation:
            return self.employee.designation
        if self.manager and self.manager.designation:
            return self.manager.designation
        return None

    @property
    def team(self) -> str | None:
        if self.employee and self.employee.team:
            return self.employee.team
        return None


def _reject_if_super_admin(claims: dict[str, Any]) -> None:
    raw_role = _normalize_role_token(claims.get("role"))
    if claims.get("is_super_admin") is True or raw_role in {"super_admin", "platform_admin", "superadmin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admin has no access to tenant announcements.",
        )
    reject_super_admin_operational_access(claims)


async def _load_role_permissions_from_db(
    db: AsyncSession,
    company_id: uuid.UUID,
    role_codes: set[str],
    employee: Employee | None,
) -> set[str]:
    if not role_codes:
        return set()

    found: set[str] = set()
    lowered = sorted({r.lower() for r in role_codes if r})

    # 1. Tenant SecurityRole + RolePermission + SecurityPermission
    stmt = (
        select(SecurityPermission.permission_code)
        .join(RolePermission, RolePermission.permission_id == SecurityPermission.id)
        .join(SecurityRole, SecurityRole.id == RolePermission.role_id)
        .where(
            SecurityRole.company_id == company_id,
            SecurityRole.is_active.is_(True),
            or_(
                func.lower(SecurityRole.role_code).in_(lowered),
                func.lower(SecurityRole.role_name).in_(lowered),
            ),
        )
    )
    rows = (await db.execute(stmt)).scalars().all()
    found.update(_expand_announcement_permission_codes(rows))

    # 2. Custom roles stored in Company.hr_settings["roles"]
    company = (
        await db.execute(select(Company).where(Company.id == company_id))
    ).scalar_one_or_none()
    if company and isinstance(company.hr_settings, dict):
        custom_roles = company.hr_settings.get("roles")
        if isinstance(custom_roles, list):
            for entry in custom_roles:
                if not isinstance(entry, dict):
                    continue
                keys = {
                    str(entry.get(k) or "").strip().lower()
                    for k in ("id", "code", "role_code", "name", "role_name")
                }
                if keys & set(lowered):
                    found.update(_expand_announcement_permission_codes(entry.get("permissions")))

    # 3. Employee-level explicit metadata overrides (if configured)
    if employee and isinstance(employee.role_metadata, dict):
        found.update(
            _expand_announcement_permission_codes(
                employee.role_metadata.get("announcement_permissions")
                or employee.role_metadata.get("permissions")
            )
        )

    return found


async def _load_manager_team_scope(
    db: AsyncSession,
    company_id: uuid.UUID,
    user_id: uuid.UUID,
    employee: Employee | None,
    manager: Manager | None,
) -> tuple[frozenset[uuid.UUID], frozenset[uuid.UUID], frozenset[uuid.UUID], frozenset[str]]:
    manager_ref_ids = {user_id}
    if employee:
        manager_ref_ids.add(employee.id)
    if manager:
        manager_ref_ids.add(manager.id)

    dept_rows = (
        await db.execute(
            select(Department.id, Department.department_name).where(
                Department.company_id == company_id,
                Department.is_deleted.is_(False),
                Department.manager_id.in_(list(manager_ref_ids)),
            )
        )
    ).all()
    managed_dept_ids = {row[0] for row in dept_rows if row[0]}
    managed_dept_names = {str(row[1]).strip() for row in dept_rows if row[1] and str(row[1]).strip()}

    conditions = [
        Employee.reporting_manager_id.in_(list(manager_ref_ids)),
        Employee.manager_id.in_(list(manager_ref_ids)),
    ]
    if managed_dept_ids:
        conditions.append(Employee.department_id.in_(list(managed_dept_ids)))

    emp_rows = (
        await db.execute(
            select(Employee.id, Employee.user_id).where(
                Employee.company_id == company_id,
                Employee.is_deleted.is_(False),
                or_(*conditions),
            )
        )
    ).all()
    team_emp_ids = {row[0] for row in emp_rows if row[0]}
    team_user_ids = {row[1] for row in emp_rows if row[1]}

    return (
        frozenset(team_emp_ids),
        frozenset(team_user_ids),
        frozenset(managed_dept_ids),
        frozenset(managed_dept_names),
    )


async def get_announcement_actor(
    claims: Annotated[dict[str, Any], Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> AnnouncementActor:
    """Resolve authenticated tenant user and strict announcement permissions."""
    _reject_if_super_admin(claims)

    user_id = _parse_uuid(claims.get("sub"), "Invalid user identity for announcements access.")
    company_id = _parse_uuid(claims.get("company_id"), "Tenant context required for announcements access.")

    raw_role = _normalize_role_token(claims.get("role"))
    normalized_claims = {**claims, "role": raw_role} if raw_role else claims
    op_role = normalize_operational_role(normalized_claims) or ""

    employee = (
        await db.execute(
            select(Employee).where(
                Employee.company_id == company_id,
                Employee.user_id == user_id,
                Employee.is_deleted.is_(False),
            )
        )
    ).scalar_one_or_none()
    manager = (
        await db.execute(
            select(Manager).where(
                Manager.company_id == company_id,
                Manager.user_id == user_id,
                Manager.is_deleted.is_(False),
            )
        )
    ).scalar_one_or_none()

    raw_emp_role = (
        _normalize_role_token(employee.role)
        if employee and employee.role and str(employee.role).strip()
        else ""
    )
    # Employee.role defaults to "employee" on all employee rows; only treat it as an
    # explicit custom enterprise role override when it is not the generic base default.
    custom_role_from_emp = (
        raw_emp_role if raw_emp_role not in {"employee", "intern"} else ""
    )
    custom_claim_role = ""
    for claim_key in ("custom_role_code", "role_code"):
        val = claims.get(claim_key)
        if isinstance(val, str) and val.strip():
            custom_claim_role = _normalize_role_token(val)
            break

    # Prioritize explicit custom enterprise role (e.g. hr_business_partner, legal_admin) over base enum role
    prioritized_roles = {r for r in (custom_claim_role, custom_role_from_emp) if r}
    candidate_roles = prioritized_roles or {r for r in (raw_role, op_role) if r}

    is_org_admin = (
        (raw_role in ORG_ADMIN_ANNOUNCEMENT_ROLES or op_role in ORG_ADMIN_ANNOUNCEMENT_ROLES)
        and raw_role not in NON_DELEGATED_ENTERPRISE_ROLES
        and custom_role_from_emp not in NON_DELEGATED_ENTERPRISE_ROLES
        and custom_claim_role not in NON_DELEGATED_ENTERPRISE_ROLES
    )

    is_full_management = is_org_admin or (
        (
            raw_role in FULL_MANAGEMENT_ANNOUNCEMENT_ROLES
            or op_role in FULL_MANAGEMENT_ANNOUNCEMENT_ROLES
            or custom_role_from_emp in FULL_MANAGEMENT_ANNOUNCEMENT_ROLES
            or custom_claim_role in FULL_MANAGEMENT_ANNOUNCEMENT_ROLES
        )
        and raw_role not in NON_DELEGATED_ENTERPRISE_ROLES
        and custom_role_from_emp not in NON_DELEGATED_ENTERPRISE_ROLES
        and custom_claim_role not in NON_DELEGATED_ENTERPRISE_ROLES
    )

    is_manager_role = (raw_role == "manager" or op_role == "manager") and not is_org_admin

    # Permission resolution priority:
    # 1. Explicit announcement permission list in JWT claims
    claims_raw_perms = claims.get("announcement_permissions")
    if claims_raw_perms is None:
        claims_raw_perms = claims.get("permissions")
    if claims_raw_perms is None:
        claims_raw_perms = claims.get("permission_codes")

    explicit_claims_perms = _expand_announcement_permission_codes(
        claims_raw_perms if isinstance(claims_raw_perms, (list, tuple, set)) else None
    )
    enforced_empty_claims = bool(claims.get("announcement_permissions_enforced"))

    # 2. DB-assigned role / custom role / employee permissions
    db_perms = await _load_role_permissions_from_db(db, company_id, candidate_roles, employee)

    resolved: set[str]
    if explicit_claims_perms or enforced_empty_claims:
        resolved = set(explicit_claims_perms)
    elif db_perms:
        resolved = set(db_perms)
    elif is_full_management:
        resolved = set(ANNOUNCEMENT_PERMISSION_SET)
    else:
        # Non-management roles (employee, intern, finance_admin, legal_admin,
        # compliance_officer, ethics_officer, posh_officer, hr_business_partner, etc.)
        # receive read & acknowledge only unless explicitly assigned management permissions.
        resolved = set(READ_ONLY_ANNOUNCEMENT_PERMISSIONS)

    team_scoped = False
    team_emp_ids: frozenset[uuid.UUID] = frozenset()
    team_user_ids: frozenset[uuid.UUID] = frozenset()
    managed_dept_ids: frozenset[uuid.UUID] = frozenset()
    managed_dept_names: frozenset[str] = frozenset()

    if is_manager_role or (manager is not None):
        (
            team_emp_ids,
            team_user_ids,
            managed_dept_ids,
            managed_dept_names,
        ) = await _load_manager_team_scope(db, company_id, user_id, employee, manager)

    return AnnouncementActor(
        user_id=user_id,
        company_id=company_id,
        raw_role=raw_role,
        operational_role=op_role or raw_role,
        permissions=frozenset(resolved),
        is_org_admin=is_org_admin,
        team_scoped=team_scoped,
        employee=employee,
        manager=manager,
        team_employee_ids=team_emp_ids,
        team_user_ids=team_user_ids,
        managed_department_ids=managed_dept_ids,
        managed_department_names=managed_dept_names,
    )


def require_announcement_permission(permission: str):
    """FastAPI dependency factory enforcing one of the 12 canonical announcement permissions."""
    if permission not in ANNOUNCEMENT_PERMISSION_SET:
        raise ValueError(f"Unknown announcement permission: {permission}")

    async def _dependency(
        actor: Annotated[AnnouncementActor, Depends(get_announcement_actor)],
    ) -> AnnouncementActor:
        actor.require(permission)
        return actor

    return _dependency
