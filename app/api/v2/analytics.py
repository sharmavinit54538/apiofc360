"""Analytics API v2 — Recruitment analytics dashboard endpoints."""

import logging
import uuid
from datetime import date, datetime
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.analytics_service import get_analytics_service
from app.core.rbac import reject_super_admin_operational_access, require_recruitment_reader
from app.db.database import get_db_session
from app.schemas.auth import APIResponse

logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/analytics",
    tags=["Recruitment Analytics v2"],
    dependencies=[Depends(require_recruitment_reader)],
)


def _tenant_id(claims: dict) -> uuid.UUID:
    reject_super_admin_operational_access(claims)
    value = claims.get("company_id") if isinstance(claims, dict) else None
    if not value:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tenant claim is required.")
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid company claim.") from exc


def _resolve_tenant_company_id(claims: dict, requested_company_id: str | None) -> str:
    caller_cid = _tenant_id(claims)
    if requested_company_id is not None and requested_company_id.strip():
        try:
            req_uuid = uuid.UUID(requested_company_id.strip())
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail="Invalid company_id query parameter.") from exc
        if req_uuid != caller_cid:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-tenant analytics access is forbidden.",
            )
    return str(caller_cid)


@router.get(
    "/dashboard",
    response_model=APIResponse[dict],
    summary="Get recruitment dashboard summary",
)
async def get_dashboard_summary(
    company_id: str | None = Query(None, description="Filter by company UUID"),
    claims: Annotated[dict, Depends(require_recruitment_reader)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Get high-level recruitment dashboard metrics."""
    effective_cid = _resolve_tenant_company_id(claims, company_id)
    svc = get_analytics_service(db)
    data = await svc.get_dashboard_summary(company_id=effective_cid)
    return APIResponse[dict](success=True, message="Dashboard summary retrieved.", data=data, errors=None)


@router.get(
    "/hiring-funnel",
    response_model=APIResponse[dict],
    summary="Get hiring funnel with stage-by-stage conversion",
)
async def get_hiring_funnel(
    company_id: str | None = Query(None),
    date_from: datetime | None = Query(None),
    date_to: datetime | None = Query(None),
    job_id: uuid.UUID | None = Query(None),
    department: str | None = Query(None),
    location: str | None = Query(None),
    claims: Annotated[dict, Depends(require_recruitment_reader)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Return hiring funnel: Applied -> Screened -> Shortlisted -> Interviewed -> Offered -> Hired."""
    effective_cid = _resolve_tenant_company_id(claims, company_id)
    svc = get_analytics_service(db)
    data = await svc.get_hiring_funnel(
        company_id=effective_cid,
        date_from=date_from,
        date_to=date_to,
        job_id=job_id,
        department=department,
        location=location,
    )
    return APIResponse[dict](success=True, message="Hiring funnel retrieved.", data=data, errors=None)


@router.get(
    "/offer-acceptance-rate",
    response_model=APIResponse[dict],
    summary="Get offer acceptance rate",
)
async def get_offer_acceptance_rate(
    company_id: str | None = Query(None),
    days: int = Query(90, ge=7, le=365, description="Period in days"),
    claims: Annotated[dict, Depends(require_recruitment_reader)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Return offer acceptance/decline rates over a period."""
    effective_cid = _resolve_tenant_company_id(claims, company_id)
    svc = get_analytics_service(db)
    data = await svc.get_offer_acceptance_rate(company_id=effective_cid, days=days)
    return APIResponse[dict](success=True, message="Offer acceptance rate retrieved.", data=data, errors=None)


@router.get(
    "/time-to-hire",
    response_model=APIResponse[dict],
    summary="Get average time-to-hire metrics",
)
async def get_time_to_hire(
    company_id: str | None = Query(None),
    days: int = Query(90, ge=7, le=365),
    claims: Annotated[dict, Depends(require_recruitment_reader)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Return average, min, max, and median time from application to offer."""
    effective_cid = _resolve_tenant_company_id(claims, company_id)
    svc = get_analytics_service(db)
    data = await svc.get_time_to_hire(company_id=effective_cid, days=days)
    return APIResponse[dict](success=True, message="Time-to-hire metrics retrieved.", data=data, errors=None)


@router.get(
    "/source-performance",
    response_model=APIResponse[dict],
    summary="Analyze sourcing channel performance",
)
async def get_source_performance(
    company_id: str | None = Query(None),
    days: int = Query(90, ge=7, le=365),
    claims: Annotated[dict, Depends(require_recruitment_reader)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Return per-source hire rate and shortlist rate."""
    effective_cid = _resolve_tenant_company_id(claims, company_id)
    svc = get_analytics_service(db)
    data = await svc.get_source_performance(company_id=effective_cid, days=days)
    return APIResponse[dict](
        success=True,
        message="Source performance retrieved.",
        data={"sources": data, "period_days": days},
        errors=None,
    )


@router.get(
    "/recruiter-performance",
    response_model=APIResponse[dict],
    summary="Get recruiter performance metrics",
)
async def get_recruiter_performance(
    company_id: str | None = Query(None),
    days: int = Query(90, ge=7, le=365),
    claims: Annotated[dict, Depends(require_recruitment_reader)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Return per-recruiter job creation and pipeline metrics."""
    effective_cid = _resolve_tenant_company_id(claims, company_id)
    svc = get_analytics_service(db)
    data = await svc.get_recruiter_performance(company_id=effective_cid, days=days)
    return APIResponse[dict](
        success=True,
        message="Recruiter performance retrieved.",
        data={"recruiters": data, "period_days": days},
        errors=None,
    )


@router.get(
    "/department",
    response_model=APIResponse[dict],
    summary="Get department-level hiring analytics",
)
async def get_department_analytics(
    company_id: str | None = Query(None),
    days: int = Query(90, ge=7, le=365),
    claims: Annotated[dict, Depends(require_recruitment_reader)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Return hiring fill rate and applicant volume per department."""
    effective_cid = _resolve_tenant_company_id(claims, company_id)
    svc = get_analytics_service(db)
    data = await svc.get_department_analytics(company_id=effective_cid, days=days)
    return APIResponse[dict](
        success=True,
        message="Department analytics retrieved.",
        data={"departments": data, "period_days": days},
        errors=None,
    )


@router.get(
    "/interview-success",
    response_model=APIResponse[dict],
    summary="Get interview completion and pass rates",
)
async def get_interview_success_rate(
    company_id: str | None = Query(None),
    days: int = Query(90, ge=7, le=365),
    claims: Annotated[dict, Depends(require_recruitment_reader)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Return interview completion rate and pass rate."""
    effective_cid = _resolve_tenant_company_id(claims, company_id)
    svc = get_analytics_service(db)
    data = await svc.get_interview_success_rate(company_id=effective_cid, days=days)
    return APIResponse[dict](success=True, message="Interview success rate retrieved.", data=data, errors=None)


@router.get("/culture", response_model=APIResponse[dict], summary="Department culture and burnout analytics")
async def get_culture_analytics(
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    from app.services.hr_analytics_service import HRAnalyticsService
    data = await HRAnalyticsService(db).get_culture_analytics(_tenant_id(claims))
    return APIResponse(success=True, message="Culture analytics retrieved.", data=data, errors=None)


@router.get("/diversity", response_model=APIResponse[dict], summary="Workforce diversity and hiring-parity analytics")
async def get_diversity_analytics(
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    from app.services.hr_analytics_service import HRAnalyticsService
    data = await HRAnalyticsService(db).get_diversity_analytics(_tenant_id(claims))
    return APIResponse(success=True, message="Diversity analytics retrieved.", data=data, errors=None)


@router.get("/attrition-risk", response_model=APIResponse[dict], summary="Explainable employee flight-risk analytics")
async def get_attrition_risk_analytics(
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    as_of_date: Optional[date] = Query(None),
    persist: bool = Query(False, description="Persist assessment snapshots after computing the response"),
    limit: int = Query(100, ge=1, le=500),
):
    from app.services.hr_analytics_service import HRAnalyticsService
    data = await HRAnalyticsService(db).get_attrition_risk_analytics(
        _tenant_id(claims), as_of_date=as_of_date, persist=persist, limit=limit,
    )
    return APIResponse(success=True, message="Attrition-risk analytics retrieved.", data=data, errors=None)
