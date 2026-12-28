"""Authorization and Permission utilities for Payroll module."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import uuid
from typing import Callable, Iterable, Optional

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.constants import (
    ADMIN_OR_MANAGER_ROLES,
    ADMIN_ROLES,
    PAYROLL_ORG_OPERATOR_ROLES,
)
from app.api.payroll.exceptions import ForbiddenException, UnauthorizedException
from app.middleware.auth import get_current_user_claims
from app.models.payroll import StatutoryComplianceConfig
from app.models.user.role import OFFICIAL_SUPER_ADMIN_EMAIL, RoleEnum

logger = logging.getLogger(__name__)

#: Error code emitted (and audited) whenever a maker tries to approve their own work.
MAKER_CHECKER_VIOLATION = "MAKER_CHECKER_VIOLATION"

# Granular P-03 Payroll Permission Identifiers (deny-by-default)
PAYROLL_READ = "payroll.read"
PAYROLL_CALCULATE = "payroll.calculate"
PAYROLL_VALIDATE = "payroll.validate"
PAYROLL_PROCESS = "payroll.process"
PAYROLL_REVIEW = "payroll.review"
PAYROLL_APPROVE = "payroll.approve"
PAYROLL_FINALIZE = "payroll.finalize"
PAYROLL_PAYMENT_INITIATE = "payroll.payment.initiate"
PAYROLL_PAYMENT_RECONCILE = "payroll.payment.reconcile"
PAYROLL_REPORTS = "payroll.reports"
PAYROLL_PAYSLIP_SELF = "payroll.payslip.self"
PAYROLL_SETTINGS_MANAGE = "payroll.settings.manage"
PAYROLL_SALARY_MANAGE = "payroll.salary.manage"
PAYROLL_FNF_MANAGE = "payroll.fnf.manage"
PAYROLL_FNF_APPROVE = "payroll.fnf.approve"

# Legacy/granular attendance & platform constants
PAYROLL_LOCK_ATTENDANCE = "payroll:lock_attendance"
PAYROLL_UNLOCK_ATTENDANCE = "payroll:unlock_attendance"
PAYROLL_PLATFORM_METRICS = "payroll.platform.metrics"

ALL_PAYROLL_PERMISSIONS: tuple[str, ...] = (
    PAYROLL_READ,
    PAYROLL_CALCULATE,
    PAYROLL_VALIDATE,
    PAYROLL_PROCESS,
    PAYROLL_REVIEW,
    PAYROLL_APPROVE,
    PAYROLL_FINALIZE,
    PAYROLL_PAYMENT_INITIATE,
    PAYROLL_PAYMENT_RECONCILE,
    PAYROLL_REPORTS,
    PAYROLL_PAYSLIP_SELF,
    PAYROLL_SETTINGS_MANAGE,
    PAYROLL_SALARY_MANAGE,
    PAYROLL_FNF_MANAGE,
    PAYROLL_FNF_APPROVE,
)

_ORG_OWNER_PERMISSIONS = frozenset(ALL_PAYROLL_PERMISSIONS) | frozenset(
    {PAYROLL_LOCK_ATTENDANCE, PAYROLL_UNLOCK_ATTENDANCE}
)
_HR_ADMIN_PERMISSIONS = frozenset(
    {
        PAYROLL_READ,
        PAYROLL_CALCULATE,
        PAYROLL_VALIDATE,
        PAYROLL_PROCESS,
        PAYROLL_REVIEW,
        PAYROLL_APPROVE,
        PAYROLL_FINALIZE,
        PAYROLL_PAYMENT_INITIATE,
        PAYROLL_PAYMENT_RECONCILE,
        PAYROLL_REPORTS,
        PAYROLL_PAYSLIP_SELF,
        PAYROLL_SETTINGS_MANAGE,
        PAYROLL_SALARY_MANAGE,
        PAYROLL_FNF_MANAGE,
        PAYROLL_FNF_APPROVE,
        PAYROLL_LOCK_ATTENDANCE,
        PAYROLL_UNLOCK_ATTENDANCE,
    }
)
_PAYROLL_ADMIN_PERMISSIONS = frozenset(
    {
        PAYROLL_READ,
        PAYROLL_CALCULATE,
        PAYROLL_VALIDATE,
        PAYROLL_PROCESS,
        PAYROLL_REVIEW,
        PAYROLL_REPORTS,
        PAYROLL_PAYSLIP_SELF,
        PAYROLL_SALARY_MANAGE,
        PAYROLL_FNF_MANAGE,
        PAYROLL_LOCK_ATTENDANCE,
        PAYROLL_PAYMENT_INITIATE,
    }
)
_FINANCE_ADMIN_PERMISSIONS = frozenset(
    {
        PAYROLL_READ,
        PAYROLL_REVIEW,
        PAYROLL_APPROVE,
        PAYROLL_FINALIZE,
        PAYROLL_PAYMENT_INITIATE,
        PAYROLL_PAYMENT_RECONCILE,
        PAYROLL_REPORTS,
        PAYROLL_PAYSLIP_SELF,
        PAYROLL_FNF_APPROVE,
    }
)
_LIMITED_EXEC_PERMISSIONS = frozenset({PAYROLL_PAYSLIP_SELF})
_SELF_ONLY_PERMISSIONS = frozenset({PAYROLL_PAYSLIP_SELF})
_EMPTY_PERMISSIONS: frozenset[str] = frozenset()

ROLE_DEFAULT_PAYROLL_PERMISSIONS: dict[str, frozenset[str]] = {
    RoleEnum.ORG_OWNER.value: _ORG_OWNER_PERMISSIONS,
    "organization_owner": _ORG_OWNER_PERMISSIONS,
    "owner": _ORG_OWNER_PERMISSIONS,
    RoleEnum.COMPANY_ADMIN.value: _ORG_OWNER_PERMISSIONS,
    RoleEnum.ADMIN.value: _ORG_OWNER_PERMISSIONS,
    RoleEnum.HR_ADMIN.value: _HR_ADMIN_PERMISSIONS,
    RoleEnum.HR_MANAGER.value: _HR_ADMIN_PERMISSIONS,
    "hr": _HR_ADMIN_PERMISSIONS,
    "hradmin": _HR_ADMIN_PERMISSIONS,
    RoleEnum.PAYROLL_ADMIN.value: _PAYROLL_ADMIN_PERMISSIONS,
    "payrolladmin": _PAYROLL_ADMIN_PERMISSIONS,
    RoleEnum.FINANCE_ADMIN.value: _FINANCE_ADMIN_PERMISSIONS,
    "financeadmin": _FINANCE_ADMIN_PERMISSIONS,
    "finance": _FINANCE_ADMIN_PERMISSIONS,
    RoleEnum.CFO.value: _FINANCE_ADMIN_PERMISSIONS,
    RoleEnum.EXECUTIVE.value: _FINANCE_ADMIN_PERMISSIONS,
    RoleEnum.CEO.value: _ORG_OWNER_PERMISSIONS,
    RoleEnum.COO.value: frozenset({PAYROLL_READ, PAYROLL_REVIEW, PAYROLL_REPORTS, PAYROLL_PAYSLIP_SELF}),
    "chro": _HR_ADMIN_PERMISSIONS,
    RoleEnum.CTO.value: _LIMITED_EXEC_PERMISSIONS,
    RoleEnum.CMO.value: _LIMITED_EXEC_PERMISSIONS,
    RoleEnum.CLO.value: _LIMITED_EXEC_PERMISSIONS,
    RoleEnum.CISO.value: _LIMITED_EXEC_PERMISSIONS,
    RoleEnum.CIO.value: _LIMITED_EXEC_PERMISSIONS,
    RoleEnum.MANAGER.value: _SELF_ONLY_PERMISSIONS,
    "lead": _SELF_ONLY_PERMISSIONS,
    "team_lead": _SELF_ONLY_PERMISSIONS,
    RoleEnum.EMPLOYEE.value: _SELF_ONLY_PERMISSIONS,
    RoleEnum.INTERN.value: _SELF_ONLY_PERMISSIONS,
    RoleEnum.IT_ADMIN.value: _EMPTY_PERMISSIONS,
    "itadmin": _EMPTY_PERMISSIONS,
    "it": _EMPTY_PERMISSIONS,
    "tech_admin": _EMPTY_PERMISSIONS,
    "system_admin": _EMPTY_PERMISSIONS,
    "it_system_admin": _EMPTY_PERMISSIONS,
    "sysadmin": _EMPTY_PERMISSIONS,
    "sys_admin": _EMPTY_PERMISSIONS,
    RoleEnum.SUPER_ADMIN.value: _EMPTY_PERMISSIONS,
}

_PERMISSION_ALIASES: dict[str, set[str]] = {
    PAYROLL_LOCK_ATTENDANCE: {PAYROLL_PROCESS, PAYROLL_CALCULATE},
    PAYROLL_UNLOCK_ATTENDANCE: {PAYROLL_SETTINGS_MANAGE},
    "payroll:view_payslips": {PAYROLL_READ},
    "payroll:manage_payslips": {PAYROLL_PROCESS, PAYROLL_SETTINGS_MANAGE},
}


def _require_authenticated(claims: dict | None) -> dict:
    """Fail-closed authentication check requiring verified claims dictionary."""
    if not claims or not isinstance(claims, dict):
        raise UnauthorizedException("Authentication required.")
    return claims


def _reject_super_admin(claims: dict | None) -> dict:
    """Fail-closed check blocking Platform Super Admin from tenant payroll/salary data."""
    verified = _require_authenticated(claims)
    if _role(verified) == RoleEnum.SUPER_ADMIN.value:
        raise ForbiddenException(
            "Super Admin is restricted to platform-level management and cannot access tenant payroll or salary data."
        )
    return verified


def _require_tenant_id(
    claims: dict | None,
    *,
    allow_super_admin_global: bool = False,
) -> Optional[uuid.UUID]:
    """Extract and validate verified company_id tenant scope from JWT claims.

    Fails closed unless the verified caller is a tenant user with a valid UUID company_id claim.
    Super Admin is strictly excluded from operational tenant payroll/salary access.
    """
    verified = _reject_super_admin(claims)
    raw = verified.get("company_id")
    if not raw:
        raise ForbiddenException("Company tenant scope is required.")
    try:
        return uuid.UUID(str(raw))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ForbiddenException("Invalid company tenant scope.") from exc


def _raw_role_str(claims: dict | None) -> Optional[str]:
    if not isinstance(claims, dict):
        return None
    role = claims.get("role")
    if not role:
        return None
    return str(role).strip().lower().replace("-", "_").replace(" ", "_")


def resolve_payroll_permissions(claims: dict | None) -> set[str]:
    """Resolve effective fail-closed payroll permissions for the authenticated caller."""
    verified = _reject_super_admin(claims)
    raw_role = _raw_role_str(verified)
    norm_role = _role(verified)
    if norm_role is None:
        return set()

    raw_permissions = verified.get("permissions")
    if raw_permissions is None:
        raw_permissions = verified.get("permission_codes")
    if raw_permissions is not None:
        if isinstance(raw_permissions, str):
            explicit = {raw_permissions.strip()} if raw_permissions.strip() else set()
        else:
            try:
                explicit = {str(p).strip() for p in raw_permissions if str(p).strip()}
            except TypeError:
                explicit = set()
        if "*" in explicit or "payroll:*" in explicit:
            if norm_role in {RoleEnum.IT_ADMIN.value, RoleEnum.MANAGER.value, RoleEnum.EMPLOYEE.value, RoleEnum.INTERN.value}:
                # Defense-in-depth: prevent wildcard token bloat from escalating IT/Employee/Manager defaults
                return set(ROLE_DEFAULT_PAYROLL_PERMISSIONS.get(norm_role, _EMPTY_PERMISSIONS))
            return set(ALL_PAYROLL_PERMISSIONS) | {PAYROLL_LOCK_ATTENDANCE, PAYROLL_UNLOCK_ATTENDANCE}
        return explicit

    if raw_role and raw_role in ROLE_DEFAULT_PAYROLL_PERMISSIONS:
        return set(ROLE_DEFAULT_PAYROLL_PERMISSIONS[raw_role])
    return set(ROLE_DEFAULT_PAYROLL_PERMISSIONS.get(norm_role, _EMPTY_PERMISSIONS))


def _require_payroll_permission(claims: dict | None, *permissions: str) -> dict:
    """Require one of the specified granular payroll permissions (strict deny-by-default)."""
    verified = _reject_super_admin(claims)
    _require_tenant_id(verified)
    effective = resolve_payroll_permissions(verified)

    for perm in permissions:
        if perm in effective:
            return verified
        aliases = _PERMISSION_ALIASES.get(perm, set())
        if aliases and (effective & aliases):
            return verified

    needed_label = ", ".join(permissions)
    raise ForbiddenException(f"Permission '{needed_label}' required.")


def require_payroll_permission(*permissions: str) -> Callable[[dict], dict]:
    """FastAPI dependency enforcing at least one granular payroll permission."""
    def _dep(claims: dict = Depends(get_current_user_claims)) -> dict:
        return _require_payroll_permission(claims, *permissions)

    return _dep


def require_platform_super_admin_metrics(claims: dict | None) -> dict:
    """Allow strictly official Super Admin to read redacted platform-level aggregate metrics only."""
    verified = _require_authenticated(claims)
    role = _role(verified)
    email = str(verified.get("email") or "").strip().lower()
    if role != RoleEnum.SUPER_ADMIN.value or (email and email != OFFICIAL_SUPER_ADMIN_EMAIL):
        raise ForbiddenException("Official Super Admin platform authorization required.")
    return verified


def _uid(claims: dict | None) -> Optional[uuid.UUID]:
    """Extract user UUID from JWT claims sub."""
    sub = claims.get("sub") if isinstance(claims, dict) else None
    if not sub:
        return None
    try:
        return uuid.UUID(str(sub))
    except (ValueError, AttributeError, TypeError):
        return None


def _role(claims: dict | None) -> Optional[str]:
    """Extract and strictly normalize role string from JWT claims using RoleEnum."""
    raw = _raw_role_str(claims)
    if not raw:
        return None
    parsed = RoleEnum.from_str(raw, strict=True)
    return parsed.value if parsed is not None else None


def _is_admin_or_manager(claims: dict | None) -> bool:
    """Check if claims contain tenant admin or manager role without failing open."""
    if not claims or not isinstance(claims, dict):
        return False
    role = _role(claims)
    if role == RoleEnum.SUPER_ADMIN.value:
        return False
    return bool(role and role in ADMIN_OR_MANAGER_ROLES)


def _require_admin_or_manager(claims: dict | None) -> None:
    """Enforce tenant admin or manager access level (fail-closed, excludes Super Admin)."""
    verified = _reject_super_admin(claims)
    role = _role(verified)
    if not role or role not in ADMIN_OR_MANAGER_ROLES:
        raise ForbiddenException("Admin or Manager role required.")


def _require_admin(claims: dict | None) -> None:
    """Enforce tenant admin access level (fail-closed, excludes Super Admin)."""
    verified = _reject_super_admin(claims)
    role = _role(verified)
    if not role or role not in ADMIN_ROLES:
        raise ForbiddenException("Admin role required.")


def _has_explicit_permission(claims: dict | None, *needed: str) -> bool:
    """Return True only when explicit permission claims include one of *needed*."""
    if not claims or not isinstance(claims, dict):
        return False
    role = _role(claims)
    if role == RoleEnum.SUPER_ADMIN.value:
        return False
    raw_permissions = claims.get("permissions")
    if raw_permissions is None:
        raw_permissions = claims.get("permission_codes")
    if raw_permissions is None:
        return False
    if isinstance(raw_permissions, str):
        perms = {raw_permissions.strip()} if raw_permissions.strip() else set()
    else:
        try:
            perms = {str(p).strip() for p in raw_permissions if str(p).strip()}
        except TypeError:
            return False
    if perms & set(needed):
        return True
    if ("*" in perms or "payroll:*" in perms) and role not in {
        RoleEnum.IT_ADMIN.value,
        RoleEnum.MANAGER.value,
        RoleEnum.EMPLOYEE.value,
        RoleEnum.INTERN.value,
    }:
        return True
    return False


async def _is_payslip_admin_authorized(
    session: AsyncSession,
    claims: dict | None,
    company_id: Optional[uuid.UUID],
) -> bool:
    """Return True if caller may inspect or manage other employees' payslips within the tenant.

    Platform Super Admin is strictly blocked. Tenant Managers are denied unless
    explicitly authorized by BOTH company policy (`hr_settings.allow_manager_payslip_access`
    or `payslip_settings.allow_manager_payslip_access`) AND backend permission claims
    (`payroll:view_payslips` / `payroll:manage_payslips` / `payroll.read`); reporting
    hierarchy alone never grants salary access.
    """
    verified = _reject_super_admin(claims)
    role = _role(verified)
    if role == RoleEnum.MANAGER.value:
        if not _has_explicit_permission(verified, "payroll:view_payslips", "payroll:manage_payslips", PAYROLL_READ):
            return False
        if company_id is None:
            return False
        from app.models.company import Company

        comp = await session.get(Company, company_id)
        if comp is None:
            return False
        hr_cfg = comp.hr_settings if isinstance(comp.hr_settings, dict) else {}
        ps_cfg = comp.payslip_settings if isinstance(comp.payslip_settings, dict) else {}
        return bool(hr_cfg.get("allow_manager_payslip_access") or ps_cfg.get("allow_manager_payslip_access"))

    effective = resolve_payroll_permissions(verified)
    return bool(effective & {PAYROLL_READ, PAYROLL_PROCESS, "payroll:view_payslips", "payroll:manage_payslips"})


async def _require_payslip_manager_or_admin(
    session: AsyncSession,
    claims: dict | None,
    company_id: Optional[uuid.UUID],
) -> None:
    """Fail-closed check for tenant payslip admin/authorized-manager operations."""
    if not await _is_payslip_admin_authorized(session, claims, company_id):
        role = _role(claims)
        if role == RoleEnum.MANAGER.value:
            raise ForbiddenException(
                "Managers cannot access other employees' payslips without explicit company policy approval and backend permissions."
            )
        raise ForbiddenException("Authorized HR/Payroll Admin access required.")


# ─────────────────────────────────────────────────────────────────────────────
# Strict Maker-Checker / Role Separation (dual control)
# ─────────────────────────────────────────────────────────────────────────────


def _as_uuid(value) -> Optional[uuid.UUID]:
    """Best-effort UUID coercion used for actor columns that may hold strings."""
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


async def is_maker_checker_enforced(
    session: AsyncSession, company_id
) -> bool:
    """Return whether strict maker-checker applies to this tenant.

    P-10 Fail-Closed Rule: Strict dual-control maker-checker is ALWAYS enforced for
    sensitive financial payroll operations even if the tenant's configuration row
    is missing, unconfigured, or attempts to disable dual control.
    """
    _ = session, company_id
    return True


async def enforce_maker_checker(
    session: AsyncSession,
    *,
    entity_type: str,
    entity_id,
    company_id,
    maker_ids: Iterable,
    approver_id,
    actor_role: Optional[str] = None,
    action: str = "APPROVE",
    before_status: Optional[str] = None,
    reason: Optional[str] = None,
) -> bool:
    """Enforce dual control on a sensitive payroll financial action (always fail-closed).

    Raises ``ForbiddenException`` (HTTP 403, code ``MAKER_CHECKER_VIOLATION``) when:
    - No authenticated approver identity is supplied, OR
    - The acting user is one of the users who initiated/processed/approved the prior
      maker step listed in ``maker_ids``.

    Every violation and every verified dual-control action is logged to ``PayrollAuditLog``.
    """
    await is_maker_checker_enforced(session, company_id)

    approver = _as_uuid(approver_id)
    makers = {m for m in (_as_uuid(mid) for mid in (maker_ids or ())) if m is not None}

    if approver is None:
        raise ForbiddenException(
            message=f"Authenticated actor identity required for maker-checker controlled {entity_type} {action}.",
            code=MAKER_CHECKER_VIOLATION,
        )

    if approver in makers:
        from app.services.payroll.audit_service import PayrollAuditService

        message = (
            f"Maker-checker violation: user '{approver}' initiated or processed this "
            f"{entity_type} and cannot also perform '{action}'. A different authorized user "
            "must perform this action."
        )
        await PayrollAuditService.log_event(
            session=session,
            entity_type=entity_type,
            entity_id=entity_id,
            action=f"{action}_REJECTED_MAKER_CHECKER",
            company_id=company_id,
            actor_id=approver,
            actor_role=actor_role,
            before_status=before_status,
            after_status=before_status,
            reason=message,
            extra_data={
                "violation": MAKER_CHECKER_VIOLATION,
                "maker_ids": [str(m) for m in sorted(makers)],
                "justification": reason,
                "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
            },
        )
        await session.commit()
        logger.warning(
            "maker_checker_violation entity=%s entity_id=%s user=%s role=%s",
            entity_type,
            entity_id,
            approver,
            actor_role,
        )
        raise ForbiddenException(message=message, code=MAKER_CHECKER_VIOLATION)

    from app.services.payroll.audit_service import PayrollAuditService

    await PayrollAuditService.log_event(
        session=session,
        entity_type=entity_type,
        entity_id=entity_id,
        action=f"{action}_MAKER_CHECKER_OK",
        company_id=company_id,
        actor_id=approver,
        actor_role=actor_role,
        before_status=before_status,
        after_status=before_status,
        reason=reason or "Dual control satisfied: acting checker differs from maker/processor.",
        extra_data={
            "maker_ids": [str(m) for m in sorted(makers)],
            "approver_id": str(approver),
            "justification": reason,
            "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
        },
    )
    return True
