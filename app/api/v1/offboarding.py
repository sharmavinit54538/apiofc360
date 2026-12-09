"""Offboarding API v1 — Aliases to existing Exit Management endpoints."""

from __future__ import annotations

from copy import copy
from fastapi import APIRouter

from app.api.exits import router as exits_router

router = APIRouter(tags=["Offboarding (Exit Management Aliases)"])

# Re-export every exits route under /offboarding instead of /exits
for _route in exits_router.routes:
    _cloned = copy(_route)
    _cloned.path = _route.path.replace("/exits", "/offboarding", 1)
    if hasattr(_cloned, "path_format"):
        _cloned.path_format = _route.path_format.replace("/exits", "/offboarding", 1)
    router.routes.append(_cloned)

# Additional offboarding-specific endpoints can be added here if needed
# For now, the existing exits router provides full functionality