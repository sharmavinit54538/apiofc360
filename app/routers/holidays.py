"""Public / Employee facing Holidays calendar router for OFC360 HRMS Core Modules."""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import normalize_operational_role, require_tenant_employee_or_above
from app.db.database import get_db_session
from app.services.core_modules.misc_service import TopLevelMiscService

router = APIRouter(prefix="/holidays", tags=["Core - Holidays"])


def _ok(data: Any, message: str = "Operation successful") -> Dict[str, Any]:
    return {"success": True, "data": data, "message": message}


def _get_cid(claims: dict) -> uuid.UUID:
    cid = claims.get("company_id")
    if not cid:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Company context missing.")
    try:
        return uuid.UUID(str(cid))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid company context.") from exc


def _get_uid(claims: dict) -> Optional[uuid.UUID]:
    uid = claims.get("sub")
    if not uid:
        return None
    try:
        return uuid.UUID(str(uid))
    except (ValueError, TypeError):
        return None


@router.get("")
@router.get("/")
async def list_holidays(
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    session: AsyncSession = Depends(get_db_session),
    year: Optional[int] = Query(None, ge=1900, le=2200),
    branch: Optional[str] = Query(None),
):
    cid = _get_cid(claims)
    uid = _get_uid(claims)
    role = normalize_operational_role(claims)
    srv = TopLevelMiscService(session)
    items = await srv.list_holidays(
        cid,
        user_id=uid if role in {"employee", "intern"} else None,
        year=year,
        branch=branch,
    )
    return _ok(items)
