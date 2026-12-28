"""Fail closed before any payroll read, including agent history and cache hits."""
from uuid import UUID
from typing import Annotated
from app.models.payroll import PayrollAuditLog

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.constants import ADMIN_ROLES
from app.api.payroll.permissions import (
    PAYROLL_READ,
    ForbiddenException,
    _raw_role_str,
    _require_payroll_permission,
    _require_tenant_id,
    _role,
    _uid,
)
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.user.role import RoleEnum


async def require_payroll_insights_access(
    request: Request,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> UUID:
    try:
        _require_payroll_permission(claims, PAYROLL_READ)
        company = _require_tenant_id(claims)
    except ForbiddenException as exc:
        raise HTTPException(403, exc.message) from exc
    role = _role(claims)
    raw_role = _raw_role_str(claims)
    if (
        role not in ADMIN_ROLES
        and role != RoleEnum.EXECUTIVE.value
        and raw_role not in {"cfo", "chro", "ceo", "coo"}
    ) or not company:
        raise HTTPException(403, "Organization payroll access required.")
    if any(value != str(company) for value in request.query_params.getlist("company_id")):
        raise HTTPException(403, "Invalid payroll company scope.")
    session.add(PayrollAuditLog(
        company_id=company, actor_id=_uid(claims), actor_role=role,
        action="ACCESS", entity_type="PayrollInsights",
        extra_data={"operation": request.scope["route"].name},
    ))
    await session.commit()
    return company
