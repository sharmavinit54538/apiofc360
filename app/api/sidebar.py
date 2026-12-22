"""Sidebar and Menu Permissions API router."""

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, status

from app.schemas.auth import APIResponse
from app.middleware.auth import get_current_user_claims

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sidebar", tags=["Sidebar Permissions"])


def _get_permissions_for_role(role: str) -> dict[str, Any]:
    role_lower = (role or "employee").lower().strip().replace("-", "_").replace(" ", "_")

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
            "leaves": False, "payroll": False, "documents": False,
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
        modules = {
            "dashboard": True, "employees": True, "departments": True,
            "managers": True, "recruitment": False, "attendance": True,
            "leaves": False, "payroll": False, "documents": True,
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
            "payroll:read",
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
        modules = {
            "dashboard": True, "employees": True, "departments": True,
            "managers": True, "recruitment": True, "attendance": True,
            "leaves": True, "payroll": True, "documents": True,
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
            "payroll:read",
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
        modules = {
            "dashboard": True, "employees": True, "departments": True,
            "managers": True, "recruitment": True, "attendance": True,
            "leaves": True, "payroll": True, "documents": True,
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
        modules = {
            "dashboard": True, "employees": True, "departments": True,
            "managers": False, "recruitment": False, "attendance": True,
            "leaves": True, "payroll": False, "documents": True,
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
        modules = {
            "dashboard": True, "employees": False, "departments": False,
            "managers": False, "recruitment": False, "attendance": True,
            "leaves": True, "payroll": True, "documents": True,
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
        {"id": "payroll", "title": "Payroll", "path": "/payroll", "icon": "banknote", "visible": modules.get("payroll", False), "permissions": ["payroll:read"]},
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

    raw_role = (claims.get("role") or "").lower().strip()
    company_id = claims.get("company_id") or "global"
    role = raw_role or "employee"

    cache_key = f"sidebar_perms:{company_id}:{role}"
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
