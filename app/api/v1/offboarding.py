"""Offboarding API v1 — Aliases to existing Exit Management endpoints (HR/Admin restricted)."""

from __future__ import annotations

from copy import copy
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from app.api.exits import router as exits_router
from app.core.rbac import normalize_operational_role, reject_super_admin_operational_access
from app.middleware.auth import get_current_user_claims

_OFFBOARDING_ALLOWED_ROLES = {
    "hr_admin",
    "it_admin",
    "executive",
    "finance_admin",
    "payroll_admin",
    "org_owner",
}


def require_offboarding_hr_admin(
    claims: Annotated[dict, Depends(get_current_user_claims)],
) -> dict:
    """Restrict /api/v1/offboarding* endpoints to HR/Admin roles (403 for employee)."""
    role = reject_super_admin_operational_access(claims)
    norm_role = normalize_operational_role(claims) or role
    if norm_role not in _OFFBOARDING_ALLOWED_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="HR or Admin access required for offboarding operations.",
        )
    return claims


router = APIRouter(
    tags=["Offboarding (Exit Management Aliases)"],
    dependencies=[Depends(require_offboarding_hr_admin)],
)

# Re-export every exits route under /offboarding instead of /exits
for _route in exits_router.routes:
    _cloned = copy(_route)
    _cloned.path = _route.path.replace("/exits", "/offboarding", 1)
    if hasattr(_cloned, "path_format"):
        _cloned.path_format = _route.path_format.replace("/exits", "/offboarding", 1)
    if hasattr(_cloned, "dependencies"):
        _cloned.dependencies = [Depends(require_offboarding_hr_admin), *(_route.dependencies or [])]
    router.routes.append(_cloned)
