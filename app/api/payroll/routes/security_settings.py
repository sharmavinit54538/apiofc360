"""FastAPI Route Handlers for Enterprise Payroll Security Management System."""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.api.payroll.dependencies import DB, Claims
from app.api.payroll.permissions import (
    PAYROLL_READ,
    PAYROLL_SETTINGS_MANAGE,
    _require_payroll_permission,
    _require_tenant_id,
)
from app.api.payroll.responses import success_response
from app.core.proxy import client_ip
from app.schemas.auth import APIResponse
from app.schemas.security_setting import (
    SecurityRoleSchema,
    RoleCreateSchema,
    SecurityPolicyUpdateSchema,
    IPWhitelistCreateSchema,
)
from app.services.security_setting_service import SecuritySettingService

router = APIRouter(prefix="/security", tags=["Enterprise Payroll Security"])


@router.get("/roles", response_model=APIResponse[List[dict]], summary="List all RBAC security roles")
@router.head("/roles")
async def list_security_roles(
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[List[dict]]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    roles = await SecuritySettingService.list_roles(db, co_id)
    return success_response(roles, "Security roles retrieved successfully.")


@router.get("/policies", response_model=APIResponse[dict], summary="Get enterprise security policies")
@router.head("/policies")
async def get_security_policy(
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    policy = await SecuritySettingService.get_security_policy(db, co_id)
    return success_response(policy, "Security policy retrieved successfully.")


@router.put("/policies", response_model=APIResponse[dict], summary="Update enterprise security policies")
async def update_security_policy(
    payload: SecurityPolicyUpdateSchema,
    request: Request = None,
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    actor_email = (claims.get("email") if claims else None) or "system_admin@ofc360.local"
    updated = await SecuritySettingService.update_security_policy(
        db,
        co_id,
        payload.model_dump(exclude_none=True),
        actor_email,
        ip_address=client_ip(request),
        browser=request.headers.get("user-agent") if request else None,
    )
    return success_response(updated, "Security policy updated successfully.")


@router.get("/sessions", response_model=APIResponse[List[dict]], summary="Get active user sessions")
async def get_active_sessions(
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[List[dict]]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    sessions = await SecuritySettingService.list_active_sessions(db, co_id)
    return success_response(sessions, "Active user sessions retrieved.")


@router.delete("/sessions/{session_id}", response_model=APIResponse[dict], summary="Revoke active user session")
async def revoke_user_session(
    session_id: uuid.UUID,
    request: Request = None,
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    actor_email = (claims.get("email") if claims else None) or "system_admin@ofc360.local"
    revoked = await SecuritySettingService.revoke_session(
        db,
        session_id,
        actor_email,
        co_id,
        ip_address=client_ip(request),
        browser=request.headers.get("user-agent") if request else None,
    )
    if not revoked:
        raise HTTPException(status_code=404, detail="Session not found.")
    return success_response({"session_id": str(session_id)}, "Session revoked successfully.")


@router.post("/logout-all", response_model=APIResponse[dict], summary="Force logout all active user sessions")
async def force_logout_all(
    request: Request = None,
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    actor_email = (claims.get("email") if claims else None) or "system_admin@ofc360.local"
    count = await SecuritySettingService.logout_all_sessions(
        db,
        actor_email,
        co_id,
        ip_address=client_ip(request),
        browser=request.headers.get("user-agent") if request else None,
    )
    return success_response({"revoked_count": count}, f"Force logged out {count} active sessions.")


@router.get("/ip-whitelist", response_model=APIResponse[List[dict]], summary="List whitelisted IP ranges")
async def get_ip_whitelist(
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[List[dict]]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    items = await SecuritySettingService.list_ip_whitelist(db, co_id)
    return success_response(items, "IP whitelist retrieved.")


@router.post("/ip-whitelist", status_code=201, response_model=APIResponse[dict], summary="Add whitelisted IP range")
async def add_ip_whitelist(
    payload: IPWhitelistCreateSchema,
    request: Request = None,
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    actor_email = (claims.get("email") if claims else None) or "system_admin@ofc360.local"
    added = await SecuritySettingService.add_ip_whitelist(
        db,
        co_id,
        payload.ip_address_or_range,
        payload.description or "",
        actor_email,
        ip_address=client_ip(request),
        browser=request.headers.get("user-agent") if request else None,
    )
    return success_response(added, "IP range whitelisted successfully.")


@router.delete("/ip-whitelist/{ip_id}", response_model=APIResponse[dict], summary="Remove whitelisted IP range")
async def delete_ip_whitelist(
    ip_id: uuid.UUID,
    request: Request = None,
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    actor_email = (claims.get("email") if claims else None) or "system_admin@ofc360.local"
    deleted = await SecuritySettingService.delete_ip_whitelist(
        db,
        co_id,
        ip_id,
        actor_email,
        ip_address=client_ip(request),
        browser=request.headers.get("user-agent") if request else None,
    )
    if not deleted:
        raise HTTPException(status_code=404, detail="IP whitelist entry not found.")
    return success_response({"id": str(ip_id)}, "IP whitelist entry removed.")


@router.get("/audit", response_model=APIResponse[List[dict]], summary="Get security audit log")
async def get_security_audit(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[List[dict]]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    logs = await SecuritySettingService.list_audit_logs(db, co_id, limit=limit, offset=offset)
    return success_response(logs, "Security audit log retrieved.")
