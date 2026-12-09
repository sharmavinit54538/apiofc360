"""Recruiter router for OFC360 / Aurix HRMS Core Modules."""

from __future__ import annotations

import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import (
    reject_super_admin_operational_access,
    require_recruitment_reader,
    require_recruitment_writer,
)
from app.db.database import get_db_session
from app.schemas.core_modules.misc import JobPostingCreateRequest
from app.services.core_modules.misc_service import RecruiterCoreService

router = APIRouter(prefix="/recruiter", tags=["Core - Recruiter"])


def _ok(data: Any, message: str = "Operation successful") -> Dict[str, Any]:
    return {"success": True, "data": data, "message": message}


def _get_cid(claims: dict) -> uuid.UUID:
    reject_super_admin_operational_access(claims)
    cid = claims.get("company_id") if isinstance(claims, dict) else None
    if not cid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant company context is required.",
        )
    try:
        return uuid.UUID(str(cid))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid company identifier in token claims.",
        ) from exc


@router.get("/jobs")
async def list_jobs(
    claims: dict = Depends(require_recruitment_reader),
    session: AsyncSession = Depends(get_db_session),
    status: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    cid = _get_cid(claims)
    srv = RecruiterCoreService(session)
    res = await srv.list_jobs(cid, status=status, page=page, limit=limit)
    return _ok(res)


@router.post("/jobs")
async def create_job(
    payload: JobPostingCreateRequest,
    claims: dict = Depends(require_recruitment_writer),
    session: AsyncSession = Depends(get_db_session),
):
    cid = _get_cid(claims)
    srv = RecruiterCoreService(session)
    job = await srv.create_job(cid, payload)
    return _ok({"id": str(job.id), "title": job.title, "status": job.status})


@router.get("/candidates")
async def list_candidates(
    claims: dict = Depends(require_recruitment_reader),
    session: AsyncSession = Depends(get_db_session),
    talent_pool: Optional[bool] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    cid = _get_cid(claims)
    srv = RecruiterCoreService(session)
    res = await srv.list_candidates(company_id=cid, page=page, limit=limit, talent_pool=talent_pool)
    return _ok(res)
