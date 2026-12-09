"""Role-based access control (RBAC) FastAPI dependencies."""

from __future__ import annotations

import logging
from typing import Annotated, Callable, Sequence
import uuid

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.user.role import OFFICIAL_SUPER_ADMIN_EMAIL, RoleEnum, UserRole

logger = logging.getLogger(__name__)

# Re-export canonical RoleEnum and UserRole
__all__ = [
    "RoleEnum",
    "UserRole",
    "OFFICIAL_SUPER_ADMIN_EMAIL",
    "ROLE_SUPER_ADMIN",
    "ROLE_HR_ADMIN",
    "ROLE_IT_ADMIN",
    "ROLE_EXECUTIVE",
    "ROLE_MANAGER",
    "ROLE_EMPLOYEE",
    "ROLE_INTERN",
    "ADMIN_ROLES",
    "ADMIN_MANAGER_ROLES",
    "EXECUTIVE_ROLES",
    "require_super_admin",
    "require_admin",
    "require_hr_admin",
    "require_it_admin",
    "require_admin_or_manager",
    "require_executive",
    "require_tenant_hr_admin",
    "require_tenant_admin",
    "require_tenant_admin_or_manager",
    "require_tenant_directory_reader",
    "require_tenant_employee_or_above",
    "reject_super_admin_operational_access",
    "normalize_operational_role",
    "require_employee_or_above",
    "require_roles",
]

ROLE_SUPER_ADMIN = RoleEnum.SUPER_ADMIN.value
ROLE_HR_ADMIN = RoleEnum.HR_ADMIN.value
ROLE_IT_ADMIN = RoleEnum.IT_ADMIN.value
ROLE_EXECUTIVE = RoleEnum.EXECUTIVE.value
ROLE_MANAGER = RoleEnum.MANAGER.value
ROLE_EMPLOYEE = RoleEnum.EMPLOYEE.value
ROLE_INTERN = RoleEnum.INTERN.value

ADMIN_ROLES = {
    ROLE_HR_ADMIN,
    ROLE_IT_ADMIN,
    "admin",
    "system_admin",
    "it_admin",
    "itadmin",
    "it_system_admin",
    "tech_admin",
    "sysadmin",
    "company_admin",
}
ADMIN_MANAGER_ROLES = {
    ROLE_HR_ADMIN,
    ROLE_IT_ADMIN,
    ROLE_MANAGER,
    ROLE_EXECUTIVE,
    "admin",
    "system_admin",
    "it_admin",
    "itadmin",
    "it_system_admin",
    "tech_admin",
    "sysadmin",
    "company_admin",
    "ceo",
    "cto",
    "cfo",
    "coo",
    "cmo",
    "clo",
    "ciso",
    "cio",
    "chro",
    "cpo",
    "executive",
    "executive_cxo",
    "cxo",
    "lead",
    "team_lead",
    "hr_manager",
}
EXECUTIVE_ROLES = {
    ROLE_SUPER_ADMIN,
    ROLE_HR_ADMIN,
    ROLE_EXECUTIVE,
    "executive",
    "executive_cxo",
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
    "cpo",
    "vp",
    "director",
}
IT_ADMIN_ROLES = {
    ROLE_IT_ADMIN,
    "it_admin",
    "itadmin",
    "it",
    "system_admin",
    "it_system_admin",
    "tech_admin",
    "sysadmin",
    "sys_admin",
}


def _is_valid_super_admin_claims(claims: dict) -> bool:
    """Validate that claims represent the official, authorized Super Admin."""
    role = (claims.get("role") or "").lower().strip()
    email = (claims.get("email") or "").lower().strip()
    if role != ROLE_SUPER_ADMIN:
        return False
    # If email is in claims, it must match the single authorized Super Admin email
    if email != OFFICIAL_SUPER_ADMIN_EMAIL:
        return False
    return True


def require_hr_admin(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Allow users with hr_admin or official super_admin roles."""
    user_role = (claims.get("role") or "").lower().strip()
    normalized = RoleEnum.from_str(user_role, strict=True)
    if user_role == ROLE_HR_ADMIN or normalized == RoleEnum.HR_ADMIN:
        return claims
    if (user_role == ROLE_SUPER_ADMIN or normalized == RoleEnum.SUPER_ADMIN) and _is_valid_super_admin_claims(claims):
        return claims

    logger.warning(
        "RBAC: HR Admin access required | user_role=%s | user_id=%s",
        claims.get("role"),
        claims.get("sub"),
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="HR Admin access required.",
    )


def require_admin(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Allow users with administrative rights (official super_admin, hr_admin, it_admin)."""
    user_role = (claims.get("role") or "").lower().strip()
    normalized = RoleEnum.from_str(user_role)
    if user_role in ADMIN_ROLES or normalized in (RoleEnum.HR_ADMIN, RoleEnum.IT_ADMIN):
        return claims
    if (user_role == ROLE_SUPER_ADMIN or normalized == RoleEnum.SUPER_ADMIN) and _is_valid_super_admin_claims(claims):
        return claims

    logger.warning(
        "RBAC: Admin/HR access required | user_role=%s | user_id=%s",
        claims.get("role"),
        claims.get("sub"),
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Admin or HR access required.",
    )


def require_admin_or_manager(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Allow users with official super_admin, hr_admin, it_admin, manager, or executive roles."""
    user_role = (claims.get("role") or "").lower().strip()
    normalized = RoleEnum.from_str(user_role)
    if user_role in ADMIN_MANAGER_ROLES or normalized in (RoleEnum.HR_ADMIN, RoleEnum.IT_ADMIN, RoleEnum.MANAGER, RoleEnum.EXECUTIVE):
        return claims
    if (user_role == ROLE_SUPER_ADMIN or normalized == RoleEnum.SUPER_ADMIN) and _is_valid_super_admin_claims(claims):
        return claims

    logger.warning(
        "RBAC: Admin/HR/Manager access required | user_role=%s | user_id=%s",
        claims.get("role"),
        claims.get("sub"),
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Admin, HR, or Manager access required.",
    )


def require_executive(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Allow users with executive, hr_admin, or official super_admin roles."""
    user_role = (claims.get("role") or "").lower().strip()
    normalized = RoleEnum.from_str(user_role)
    if user_role in EXECUTIVE_ROLES or normalized in (RoleEnum.EXECUTIVE, RoleEnum.HR_ADMIN):
        return claims
    if (user_role == ROLE_SUPER_ADMIN or normalized == RoleEnum.SUPER_ADMIN):
        if not _is_valid_super_admin_claims(claims):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Super Admin access required.",
            )
        return claims

    logger.warning(
        "RBAC: Executive access required | user_role=%s | user_id=%s",
        claims.get("role"),
        claims.get("sub"),
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Executive access required.",
    )


def require_it_admin(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Allow IT admin or official super_admin users."""
    user_role = (claims.get("role") or "").lower().strip()
    normalized = RoleEnum.from_str(user_role)
    if user_role in IT_ADMIN_ROLES or normalized == RoleEnum.IT_ADMIN:
        return claims
    if (user_role == ROLE_SUPER_ADMIN or normalized == RoleEnum.SUPER_ADMIN) and _is_valid_super_admin_claims(claims):
        return claims

    logger.warning(
        "RBAC: IT Admin access required | user_role=%s | user_id=%s",
        claims.get("role"),
        claims.get("sub"),
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="IT Admin access required.",
    )


def require_employee_or_above(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Ensure request is from an authenticated user with a recognized platform role."""
    user_role = (claims.get("role") or "").lower().strip()
    normalized = RoleEnum.from_str(user_role, strict=True)
    all_valid_roles = {r.value for r in RoleEnum}
    if user_role in all_valid_roles or normalized is not None:
        if (user_role == ROLE_SUPER_ADMIN or normalized == RoleEnum.SUPER_ADMIN) and not _is_valid_super_admin_claims(claims):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Super Admin access required.",
            )
        return claims

    logger.warning(
        "RBAC: Valid role required | user_role=%s | user_id=%s",
        claims.get("role"),
        claims.get("sub"),
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Access denied.",
    )


def require_roles(*allowed_roles: RoleEnum | str) -> Callable[[dict], dict]:
    """Dependency factory that restricts route access to specified roles."""
    normalized_allowed: set[str] = set()
    for r in allowed_roles:
        if isinstance(r, RoleEnum):
            normalized_allowed.add(r.value)
        elif isinstance(r, str):
            normalized_allowed.add(RoleEnum.from_str(r).value)

    def _role_checker(claims: Annotated[dict, Depends(get_current_user_claims)]) -> dict:
        raw_role = (claims.get("role") or "").lower().strip()
        parsed_role = RoleEnum.from_str(raw_role, strict=True)
        normalized_role = parsed_role.value if parsed_role is not None else None
        if raw_role in normalized_allowed or normalized_role in normalized_allowed:
            if normalized_role == ROLE_SUPER_ADMIN and not _is_valid_super_admin_claims(claims):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Super Admin access required.",
                )
            return claims

        # Super admin always allowed unless specifically disallowed
        if normalized_role == ROLE_SUPER_ADMIN and _is_valid_super_admin_claims(claims):
            return claims

        logger.warning(
            "RBAC: Insufficient role permissions | required=%s | user_role=%s | user_id=%s",
            normalized_allowed,
            raw_role,
            claims.get("sub"),
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions to access this resource.",
        )

    return _role_checker


async def require_super_admin(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession | None, Depends(get_db_session)] = None,
    request: Request = None,
) -> dict:
    """Allow only the official, active Super Admin identity (superadmin@ofc360.com)."""
    user_role = (claims.get("role") or "").lower().strip()
    claim_email = (claims.get("email") or "").lower().strip()

    # 1. Strict role claim check
    if user_role != ROLE_SUPER_ADMIN:
        logger.warning(
            "RBAC: Super admin role required | user_role=%s | user_id=%s",
            claims.get("role"),
            claims.get("sub"),
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admin access required.",
        )

    # 2. Strict email claim check if claim email is present
    if claim_email and claim_email != OFFICIAL_SUPER_ADMIN_EMAIL:
        logger.warning(
            "RBAC: Non-authorized email attempted Super Admin access | email=%s | user_id=%s",
            claim_email,
            claims.get("sub"),
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admin access required.",
        )

    # 3. Database-level immutable identity and active status verification
    if session is not None:
        user_id_raw = claims.get("sub")
        if not user_id_raw:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token payload.",
            )
        try:
            user_id = uuid.UUID(str(user_id_raw))
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid user ID in token.",
            )

        cached_user = getattr(request.state, "_validated_user", None) if request is not None else None
        if (
            cached_user is not None
            and str(getattr(cached_user, "id", "")) == str(user_id)
            and not getattr(cached_user, "is_deleted", False)
        ):
            user = cached_user
        else:
            from app.repositories.auth_repository import AuthRepository
            repo = AuthRepository(session)
            user = await repo.get_user_by_id(user_id)
        if not user or user.is_deleted:
            logger.warning("RBAC: Super Admin resolution failed: User %s not found in DB or is deleted.", user_id)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="User account no longer exists.",
            )
        if not user.is_active:
            logger.warning("RBAC: Super Admin resolution rejected: User %s is inactive.", user_id)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User account is inactive or disabled.",
            )

        db_role = user.role.value if hasattr(user.role, "value") else str(user.role).lower()
        db_email = (user.email or "").strip().lower()

        if db_email != OFFICIAL_SUPER_ADMIN_EMAIL or db_role != ROLE_SUPER_ADMIN:
            logger.warning(
                "RBAC: Super Admin identity check failed: DB user (email=%s, role=%s) does not match required superadmin.",
                db_email,
                db_role,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Super Admin access required.",
            )

    return claims


import uuid as _rbac_uuid  # noqa: E402

_TENANT_RECRUITER_ALIASES = frozenset({"recruiter", "talent_acquisition", "ta", "ta_specialist", "recruiting"})
_TENANT_HR_ADMIN_ALIASES = frozenset({"hr_admin", "hr", "admin", "company_admin", "hr_manager"})
_TENANT_IT_ADMIN_ALIASES = frozenset({"it_admin", "it", "itadmin", "tech_admin", "system_admin"})
_TENANT_EXECUTIVE_ALIASES = frozenset(
    {"executive", "exec", "cxo", "ceo", "cto", "cfo", "coo", "chro", "cio", "ciso", "vp"}
)
_TENANT_MANAGER_ALIASES = frozenset({"manager", "mgr", "lead", "team_lead", "dept_manager"})
_TENANT_EMPLOYEE_ALIASES = frozenset({"employee", "emp", "staff", "user"})
_TENANT_INTERN_ALIASES = frozenset({"intern", "trainee"})
_TENANT_SUPER_ADMIN_ALIASES = frozenset({"super_admin", "superadmin", "platform_admin", "root"})


def normalize_operational_role(claims: dict | None) -> str:
    """Strictly normalize a caller's role claim without falling open to employee."""
    if not isinstance(claims, dict):
        return ""
    raw = str(claims.get("role") or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not raw:
        return ""
    if raw in _TENANT_SUPER_ADMIN_ALIASES:
        return RoleEnum.SUPER_ADMIN.value
    if raw in _TENANT_RECRUITER_ALIASES:
        return "recruiter"
    parsed = RoleEnum.from_str(raw, strict=True)
    if parsed is not None:
        return parsed.value
    if raw in _TENANT_HR_ADMIN_ALIASES:
        return RoleEnum.HR_ADMIN.value
    if raw in _TENANT_IT_ADMIN_ALIASES:
        return RoleEnum.IT_ADMIN.value
    if raw in _TENANT_EXECUTIVE_ALIASES:
        return RoleEnum.EXECUTIVE.value
    if raw in _TENANT_MANAGER_ALIASES:
        return RoleEnum.MANAGER.value
    if raw in _TENANT_EMPLOYEE_ALIASES:
        return RoleEnum.EMPLOYEE.value
    if raw in _TENANT_INTERN_ALIASES:
        return RoleEnum.INTERN.value
    return ""


def reject_super_admin_operational_access(claims: dict | None) -> str:
    """Block Super Admin from tenant operational APIs and enforce valid UUID company_id."""
    if not isinstance(claims, dict) or not claims.get("sub"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )
    role = normalize_operational_role(claims)
    if role == RoleEnum.SUPER_ADMIN.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admin is restricted to platform-level management and cannot access tenant operational resources.",
        )
    if not role:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. Unrecognized user role.",
        )
    raw_company_id = claims.get("company_id")
    if not raw_company_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is not associated with a company.",
        )
    try:
        _rbac_uuid.UUID(str(raw_company_id))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid company association.",
        ) from exc
    return role


def require_tenant_hr_admin(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Require tenant HR Admin role; strictly excludes Super Admin and non-HR roles."""
    role = reject_super_admin_operational_access(claims)
    if role != RoleEnum.HR_ADMIN.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. HR Admin access required.",
        )
    return claims


def require_tenant_admin(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Require tenant HR Admin or IT Admin; strictly excludes Super Admin."""
    role = reject_super_admin_operational_access(claims)
    if role not in {RoleEnum.HR_ADMIN.value, RoleEnum.IT_ADMIN.value}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. Tenant Administrator privileges required.",
        )
    return claims


def require_tenant_admin_or_manager(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Require tenant Admin, Manager, or Executive; strictly excludes Super Admin."""
    role = reject_super_admin_operational_access(claims)
    if role not in {
        RoleEnum.HR_ADMIN.value,
        RoleEnum.IT_ADMIN.value,
        RoleEnum.MANAGER.value,
        RoleEnum.EXECUTIVE.value,
    }:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. Administrator or Manager privileges required.",
        )
    return claims


def require_tenant_directory_reader(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Require HR Admin, IT Admin, Manager, Executive, or Recruiter within tenant."""
    role = reject_super_admin_operational_access(claims)
    if role not in {
        RoleEnum.HR_ADMIN.value,
        RoleEnum.IT_ADMIN.value,
        RoleEnum.MANAGER.value,
        RoleEnum.EXECUTIVE.value,
        "recruiter",
    }:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. Employee directory privileges required.",
        )
    return claims


def require_tenant_employee_or_above(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Require any authenticated tenant employee role; strictly excludes Super Admin."""
    reject_super_admin_operational_access(claims)
    return claims


async def require_recruitment_writer(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Require HR Admin, Recruiter, IT Admin, or Manager with explicit recruitment permission. Strictly excludes Super Admin."""
    role = reject_super_admin_operational_access(claims)
    if role in {RoleEnum.HR_ADMIN.value, RoleEnum.IT_ADMIN.value, "recruiter"}:
        return claims
    if role == RoleEnum.MANAGER.value:
        perms = {str(p).lower() for p in (claims.get("permissions") or [])}
        if perms & {"recruitment:manage", "recruitment:write", "jobs:write", "all"}:
            return claims
        try:
            from sqlalchemy import and_, select
            from app.models.manager import Manager

            uid = _rbac_uuid.UUID(str(claims["sub"]))
            cid = _rbac_uuid.UUID(str(claims["company_id"]))
            res = await session.execute(
                select(Manager.can_manage_recruitment).where(
                    and_(
                        Manager.user_id == uid,
                        Manager.company_id == cid,
                        Manager.is_deleted == False,  # noqa: E712
                    )
                )
            )
            allowed = res.scalar_one_or_none()
            if allowed is True:
                return claims
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Managers require explicit recruitment requisition permission to create or manage jobs.",
        )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Access denied. Recruitment or HR Admin privileges required.",
    )


def require_recruitment_reader(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Require HR Admin, Recruiter, IT Admin, Manager, or Executive within tenant. Strictly excludes Super Admin."""
    role = reject_super_admin_operational_access(claims)
    if role not in {
        RoleEnum.HR_ADMIN.value,
        RoleEnum.IT_ADMIN.value,
        RoleEnum.MANAGER.value,
        RoleEnum.EXECUTIVE.value,
        "recruiter",
    }:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. Recruitment access privileges required.",
        )
    return claims
