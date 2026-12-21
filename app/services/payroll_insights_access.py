"""Fail closed before any payroll read, including agent history and cache hits."""
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.constants import PAYROLL_ORG_OPERATOR_ROLES
from app.api.payroll.permissions import (
    PAYROLL_READ, ForbiddenException, _require_payroll_permission, _require_tenant_id, _role, _uid,
)
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims


async def require_payroll_insights_access(
    request: Request,
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> UUID:
    try:
        _require_payroll_permission(claims, PAYROLL_READ)
        company = _require_tenant_id(claims)
    except ForbiddenException as exc:
        raise HTTPException(403, exc.message) from exc
    role = _role(claims)
    if role not in PAYROLL_ORG_OPERATOR_ROLES or not company:
        raise HTTPException(403, "Organization payroll access required.")
    if any(value != str(company) for value in request.query_params.getlist("company_id")):
        raise HTTPException(403, "Invalid payroll company scope.")
    from app.models.payroll import PayrollAuditLog
    session.add(PayrollAuditLog(
        company_id=company, actor_id=_uid(claims), actor_role=role,
        action="ACCESS", entity_type="PayrollInsights",
        extra_data={"operation": request.scope["route"].name},
    ))
    await session.commit()
    return company
