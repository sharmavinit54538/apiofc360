"""Tenant Branches API routes."""

from __future__ import annotations

import math
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import reject_super_admin_operational_access
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.company import Branch
from app.schemas.auth import APIResponse

router = APIRouter(prefix="/branches", tags=["Branches"])


def _serialize_branch(branch: Branch) -> dict[str, Any]:
    return {
        "id": str(branch.id),
        "company_id": str(branch.company_id),
        "legal_entity_id": str(branch.legal_entity_id) if branch.legal_entity_id else None,
        "branch_manager_id": str(branch.branch_manager_id) if branch.branch_manager_id else None,
        "name": branch.name,
        "branch_name": branch.name,
        "code": branch.code,
        "state_code": branch.state_code,
        "timezone": branch.timezone or "Asia/Kolkata",
        "address": branch.address,
        "is_active": bool(branch.is_active),
        "created_at": branch.created_at.isoformat() if branch.created_at else None,
        "updated_at": branch.updated_at.isoformat() if branch.updated_at else None,
    }


def _company_id_from_claims(claims: dict[str, Any]) -> uuid.UUID:
    reject_super_admin_operational_access(claims)
    try:
        return uuid.UUID(str(claims.get("company_id")))
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant context required to access branches.",
        ) from exc


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict[str, Any]],
    summary="List tenant branches",
)
async def list_branches(
    claims: Annotated[dict[str, Any], Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    search: str | None = Query(None, max_length=120),
    is_active: bool | None = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=500),
) -> APIResponse[dict[str, Any]]:
    company_id = _company_id_from_claims(claims)

    filters: list[Any] = [Branch.company_id == company_id]
    if is_active is not None:
        filters.append(Branch.is_active.is_(is_active))
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        filters.append(or_(Branch.name.ilike(pattern), Branch.code.ilike(pattern)))

    total = (
        await db.execute(select(func.count(Branch.id)).where(*filters))
    ).scalar() or 0
    rows = (
        await db.execute(
            select(Branch)
            .where(*filters)
            .order_by(Branch.name.asc())
            .offset((page - 1) * limit)
            .limit(limit)
        )
    ).scalars().all()

    total_pages = max(1, math.ceil(total / limit)) if total else 1
    return APIResponse[dict[str, Any]](
        success=True,
        message="Branches retrieved successfully.",
        data={
            "items": [_serialize_branch(b) for b in rows],
            "total": int(total),
            "page": page,
            "limit": limit,
            "page_size": limit,
            "total_pages": total_pages,
        },
        errors=None,
    )


@router.get(
    "/{branch_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict[str, Any]],
    summary="Get branch details",
)
async def get_branch(
    branch_id: uuid.UUID,
    claims: Annotated[dict[str, Any], Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[dict[str, Any]]:
    company_id = _company_id_from_claims(claims)
    branch = (
        await db.execute(
            select(Branch).where(Branch.id == branch_id, Branch.company_id == company_id)
        )
    ).scalar_one_or_none()
    if branch is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Branch not found.",
        )
    return APIResponse[dict[str, Any]](
        success=True,
        message="Branch retrieved successfully.",
        data=_serialize_branch(branch),
        errors=None,
    )
