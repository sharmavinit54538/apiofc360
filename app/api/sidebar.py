"""Sidebar and Menu Permissions API router."""

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, status

from app.api.payroll.permissions import (
    PAYROLL_APPROVE,
    PAYROLL_READ,
    ROLE_DEFAULT_PAYROLL_PERMISSIONS,
    resolve_payroll_permissions,
)
from app.models.user.role import RoleEnum
from app.schemas.auth import APIResponse
from app.middleware.auth import get_current_user_claims

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sidebar", tags=["Sidebar Permissions"])


def _resolve_default_payroll_perms(role_lower: str) -> list[str]:
    """Return canonical payroll.* permissions for a normalized role (empty for super_admin)."""
    if role_lower == "super_admin":
        return []
    if role_lower in ROLE_DEFAULT_PAYROLL_PERMISSIONS:
        return sorted(ROLE_DEFAULT_PAYROLL_PERMISSIONS[role_lower])
    parsed = RoleEnum.from_str(role_lower, strict=True)
    if parsed is None:
        return []
    return sorted(ROLE_DEFAULT_PAYROLL_PERMISSIONS.get(parsed.value, frozenset()))


def _merge_unique(base: list[str], extra: list[str]) -> list[str]:
    seen = set(base)
    merged = list(base)
    for item in extra:
        if item not in seen:
            merged.append(item)
            seen.add(item)
    return merged


def _get_permissions_for_role(
    role: str,
    *,
    explicit_payroll_perms: list[str] | None = None,
) -> dict[str, Any]:
    role_lower = (role or "employee").lower().strip().replace("-", "_").replace(" ", "_")
    payroll_perms = (
        sorted(set(explicit_payroll_perms))
        if role_lower != "super_admin" and explicit_payroll_perms is not None
        else _resolve_default_payroll_perms(role_lower)
    )
    has_payroll_read = PAYROLL_READ in payroll_perms
    has_payroll_approve = PAYROLL_APPROVE in payroll_perms

    if role_lower in {"super_admin"}:
        # Platform Super Admin has platform-level analytics/control center ONLY, zero tenant operational HR/roster CRUD.
        perms = [
            "platform:metrics.read",
            "platform:tenants.read",
            "platform:settings.read",
            "platform:settings.write",
        ]
        modules = {
            "dashboard": True, "employees": False, "departments": False,
            "managers": False, "recruitment": False, "attendance": False,
            "rosters": False,
            "leaves": False, "payroll": False, "payroll_approval": False, "documents": False,
            "exits": False,
            "settings": True, "exports": False, "analytics": True,
            "announcements": False,
        }
    elif role_lower in {"it_admin", "admin", "system_admin", "sysadmin"}:
        perms = [
            "dashboard:read",
            "employees:read", "employees:write",
            "departments:read", "departments:write",
            "managers:read",
            "attendance:read",
            "documents:read", "documents:write",
            "exits:read",
            "announcements.read", "announcements.create", "announcements.update",
            "announcements.publish", "announcements.schedule", "announcements.archive",
            "announcements.restore", "announcements.delete", "announcements.pin",
            "announcements.acknowledge", "announcements.analytics.read", "announcements.categories.manage",
            "settings:read", "settings:write",
            "reports:read", "exports:read",
            "analytics:read",
        ]
        perms = _merge_unique(perms, payroll_perms)
        modules = {
            "dashboard": True, "employees": True, "departments": True,
            "managers": True, "recruitment": False, "attendance": True,
            "leaves": False, "payroll": has_payroll_read or has_payroll_approve,
            "payroll_approval": has_payroll_approve, "documents": True,
            "exits": True,
            "settings": True, "exports": True, "analytics": True,
            "announcements": True,
        }
    elif role_lower in {"executive", "ceo", "cto", "cfo", "coo", "cmo", "clo", "ciso", "cio", "cxo"}:
        perms = [
            "dashboard:read",
            "employees:read",
            "departments:read",
            "managers:read",
            "attendance:read",
            "leaves:read",
            "recruitment:read",
            "documents:read",
            "exits:read",
            "announcements.read", "announcements.create", "announcements.update",
            "announcements.publish", "announcements.schedule", "announcements.archive",
            "announcements.restore", "announcements.delete", "announcements.pin",
            "announcements.acknowledge", "announcements.analytics.read", "announcements.categories.manage",
            "reports:read", "exports:read",
            "analytics:read",
        ]
        if has_payroll_read:
            perms.append("payroll:read")
        perms = _merge_unique(perms, payroll_perms)
        modules = {
            "dashboard": True, "employees": True, "departments": True,
            "managers": True, "recruitment": True, "attendance": True,
            "leaves": True, "payroll": has_payroll_read or has_payroll_approve,
            "payroll_approval": has_payroll_approve, "documents": True,
            "exits": True,
            "settings": False, "exports": True, "analytics": True,
            "announcements": True,
        }
    elif role_lower in {"hr_admin", "hr", "hr_manager", "hr_head", "org_owner", "company_admin"}:
        perms = [
            "dashboard:read",
            "employees:read", "employees:write", "employees:create",
            "departments:read", "departments:write",
            "managers:read",
            "attendance:read", "attendance:write",
            "leaves:read", "leaves:write", "leaves:approve",
            "recruitment:read", "recruitment:write",
            "documents:read", "documents:write",
            "exits:read", "exits:write",
            "announcements.read", "announcements.create", "announcements.update",
            "announcements.publish", "announcements.schedule", "announcements.archive",
            "announcements.restore", "announcements.delete", "announcements.pin",
            "announcements.acknowledge", "announcements.analytics.read", "announcements.categories.manage",
            "reports:read", "exports:read",
            "analytics:read",
        ]
        if has_payroll_read or role_lower == "hr_head":
            perms.append("payroll:read")
        perms = _merge_unique(perms, payroll_perms)
        modules = {
            "dashboard": True, "employees": True, "departments": True,
            "managers": True, "recruitment": True, "attendance": True,
            "leaves": True, "payroll": has_payroll_read or has_payroll_approve or role_lower == "hr_head",
            "payroll_approval": has_payroll_approve, "documents": True,
            "exits": True,
            "settings": False, "exports": True, "analytics": True,
            "announcements": True,
        }
    elif role_lower in {"manager", "dept_manager", "team_lead"}:
        perms = [
            "dashboard:read",
            "employees:read",
            "departments:read",
            "attendance:read", "attendance:write",
            "leaves:read", "leaves:approve",
            "timesheets:read", "timesheets:approve",
            "documents:read",
            "exits:read",
            "announcements.read", "announcements.create", "announcements.update",
            "announcements.publish", "announcements.schedule", "announcements.archive",
            "announcements.restore", "announcements.delete", "announcements.pin",
            "announcements.acknowledge", "announcements.analytics.read", "announcements.categories.manage",
            "reports:read",
        ]
        perms = _merge_unique(perms, payroll_perms)
        modules = {
            "dashboard": True, "employees": True, "departments": True,
            "managers": False, "recruitment": False, "attendance": True,
            "leaves": True, "payroll": has_payroll_read or has_payroll_approve,
            "payroll_approval": has_payroll_approve, "documents": True,
            "exits": True,
            "settings": False, "exports": False, "analytics": False,
            "announcements": True,
        }
    else:
        # Standard employee / enterprise non-announcement-admin roles
        perms = [
            "dashboard:read",
            "portal:access",
            "checkin:create",
            "leaves:request",
            "attendance:read",
            "payslip:read",
            "announcements.read",
            "announcements.acknowledge",
        ]
        perms = _merge_unique(perms, payroll_perms)
        modules = {
            "dashboard": True, "employees": False, "departments": False,
            "managers": False, "recruitment": False, "attendance": True,
            "leaves": True, "payroll": True, "payroll_approval": has_payroll_approve,
            "documents": True,
            "settings": False, "exports": False, "analytics": False,
            "announcements": True,
        }

    sidebar_items = [
        {"id": "dashboard", "title": "Dashboard", "path": "/dashboard", "icon": "layout-dashboard", "visible": modules.get("dashboard", True), "permissions": ["dashboard:read"]},
        {"id": "announcements", "title": "Announcements", "path": "/dashboard/announcements", "icon": "megaphone", "visible": modules.get("announcements", False), "permissions": ["announcements.read"]},
        {"id": "employees", "title": "Employees", "path": "/employees", "icon": "users", "visible": modules.get("employees", False), "permissions": ["employees:read"]},
        {"id": "departments", "title": "Departments", "path": "/departments", "icon": "building", "visible": modules.get("departments", False), "permissions": ["departments:read"]},
        {"id": "managers", "title": "Managers", "path": "/managers", "icon": "user-check", "visible": modules.get("managers", False), "permissions": ["managers:read"]},
        {"id": "recruitment", "title": "Recruitment & ATS", "path": "/recruitment", "icon": "briefcase", "visible": modules.get("recruitment", False), "permissions": ["recruitment:read"]},
        {"id": "attendance", "title": "Attendance", "path": "/attendance", "icon": "calendar-check", "visible": modules.get("attendance", False), "permissions": ["attendance:read"]},
        {"id": "leaves", "title": "Leave Management", "path": "/leaves", "icon": "plane-takeoff", "visible": modules.get("leaves", False), "permissions": ["leaves:read"]},
        {"id": "payroll", "title": "Payroll", "path": "/payroll", "icon": "banknote", "visible": bool(modules.get("payroll", False) or modules.get("payroll_approval", False)), "permissions": ["payroll:read", "payroll.read", "payroll.approve"]},
        {"id": "payroll_approval", "title": "Payroll Approval", "path": "/dashboard/payroll", "icon": "check-circle", "visible": modules.get("payroll_approval", False), "permissions": ["payroll.approve"]},
        {"id": "documents", "title": "Documents", "path": "/documents", "icon": "folder", "visible": modules.get("documents", False), "permissions": ["documents:read"]},
        {"id": "exits", "title": "Exit Management", "path": "/dashboard/hr-operations/exit-management", "icon": "log-out", "visible": modules.get("exits", False), "permissions": ["exits:read"]},
        {"id": "settings", "title": "Settings", "path": "/settings", "icon": "settings", "visible": modules.get("settings", False), "permissions": ["settings:write"]}
    ]

    return {
        "role": role_lower,
        "permissions": perms,
        "modules": modules,
        "sidebar": [item for item in sidebar_items if item["visible"]],
        "all_sidebar": sidebar_items,
    }


@router.get(
    "/permissions",
    status_code=status.HTTP_200_OK,
    summary="Get sidebar navigation permissions and menu structure",
)
@router.get(
    "/permissions/",
    status_code=status.HTTP_200_OK,
    include_in_schema=False,
)
@router.get(
    "",
    status_code=status.HTTP_200_OK,
    include_in_schema=False,
)
async def get_sidebar_permissions(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> APIResponse[dict]:
    """Return permissions, enabled modules, and sidebar navigation menu items for the current user."""
    from app.core.cache import cache_get, cache_set

    raw_role = (claims.get("role") or "").lower().strip().replace("-", "_").replace(" ", "_")
    company_id = claims.get("company_id") or "global"
    role = raw_role or "employee"

    has_explicit_perms = claims.get("permissions") is not None or claims.get("permission_codes") is not None
    if has_explicit_perms:
        explicit_payroll_perms = [] if role == "super_admin" else sorted(resolve_payroll_permissions(claims))
        cached_data = _get_permissions_for_role(role, explicit_payroll_perms=explicit_payroll_perms)
    else:
        cache_key = f"sidebar_perms:v2:{company_id}:{role}"
        cached_data = cache_get(cache_key)
        if cached_data is None:
            cached_data = _get_permissions_for_role(role)
            cache_set(cache_key, cached_data, ttl_seconds=300.0)

    return APIResponse[dict](
        success=True,
        message="Sidebar permissions retrieved successfully.",
        data=cached_data,
        errors=None,
    )
