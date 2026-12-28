"""Job Management API routes."""

import uuid
from typing import Annotated, Any, Dict, List, Optional
from decimal import Decimal
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query, status, Request, Response, HTTPException
from pydantic import BaseModel

from app.core.rbac import (
    reject_super_admin_operational_access,
    require_recruitment_reader,
    require_recruitment_writer,
    require_tenant_admin,
)
from app.middleware.auth import get_current_user_claims, get_current_user_claims_optional
from app.db.database import get_db_session
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.audit_log import AuditLog
from app.schemas.auth import APIResponse
from app.schemas.recruitment import (
    JobCreate,
    JobListResponse,
    JobResponse,
    JobUpdate,
    JobPublishResponse,
    JobPublishRequest,
    JobDuplicateRequest,
    JobDescriptionStructuredRequest,
    JobDescriptionStructuredResponse,
    JobDescriptionModifyStructuredRequest,
)
from app.services.recruitment_service import RecruitmentService, get_recruitment_service

def _extract_company_id(claims: dict | None) -> uuid.UUID | None:
    if not isinstance(claims, dict):
        return None
    raw = claims.get("company_id")
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError):
        return None


router = APIRouter(prefix="/jobs", tags=["Job Management"])

@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[JobResponse],
    summary="Create a new job posting",
)
async def create_job(
    payload: JobCreate,
    request: Request,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[JobResponse]:
    """Create a new job posting (Draft or Published). HR Admin, Recruiter, or permitted Manager only; Super Admin excluded."""
    user_id = uuid.UUID(claims["sub"])
    company_id = _extract_company_id(claims)
    if company_id is not None and getattr(service, "session", None) is not None:
        job_status = (getattr(payload, "status", None) or "DRAFT").strip().upper()
        if job_status != "DRAFT":
            from app.services.entitlement_service import assert_feature_enabled
            await assert_feature_enabled(service.session, company_id, "recruitment")
    idem_key = request.headers.get("Idempotency-Key")
    job = await service.create_job(user_id, payload, company_id, idempotency_key=idem_key) if idem_key else await service.create_job(user_id, payload, company_id)
    return APIResponse[JobResponse](
        success=True,
        message="Job posting created successfully.",
        data=job,
        errors=None,
    )

@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobListResponse],
    summary="List all job postings",
)
async def list_jobs(
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    status_filter: str | None = Query(None, alias="status", description="Filter by status (DRAFT/PUBLISHED/CLOSED)"),
    search: str | None = Query(None, description="Search by title or department"),
    department: str | None = Query(None, description="Filter by department"),
    category: str | None = Query(None, description="Filter by category"),
    location: str | None = Query(None, description="Filter by location"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
) -> APIResponse[JobListResponse]:
    """List job postings scoped strictly to caller's organization."""
    company_id = _extract_company_id(claims)
    result = await service.list_jobs(
        status=status_filter,
        search=search,
        department=department,
        location=location,
        category=category,
        company_id=company_id,
        page=page,
        limit=limit,
    )
    return APIResponse[JobListResponse](
        success=True,
        message="Job postings retrieved successfully.",
        data=result,
        errors=None,
    )

@router.get(
    "/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobResponse],
    summary="Get job posting by ID",
)
async def get_job(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[JobResponse]:
    """Retrieve details of a job posting within the caller's organization."""
    company_id = _extract_company_id(claims)
    job = await service.get_job(id, company_id=company_id)
    return APIResponse[JobResponse](
        success=True,
        message="Job details retrieved successfully.",
        data=job,
        errors=None,
    )

@router.put(
    "/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobResponse],
    summary="Update job posting",
)
async def update_job(
    id: uuid.UUID,
    payload: JobUpdate,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[JobResponse]:
    """Update details of a job posting."""
    user_id = uuid.UUID(claims["sub"])
    company_id = _extract_company_id(claims)
    job = await service.update_job(user_id, id, payload, company_id=company_id)
    return APIResponse[JobResponse](
        success=True,
        message="Job posting updated successfully.",
        data=job,
        errors=None,
    )

@router.delete(
    "/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Delete a job posting",
)
async def delete_job(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[None]:
    """Soft delete a job posting. Tenant HR/IT Admin only."""
    user_id = uuid.UUID(claims["sub"])
    company_id = _extract_company_id(claims)
    await service.delete_job(user_id, id, company_id=company_id)
    return APIResponse[None](
        success=True,
        message="Job posting deleted successfully.",
        data=None,
        errors=None,
    )


@router.get(
    "/{id}/publish",
    response_model=APIResponse[list[JobPublishResponse]],
    summary="Get job publish channels",
)
async def get_publish_channels(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[list[JobPublishResponse]]:
    """Retrieve all publish channels for a job posting."""
    company_id = _extract_company_id(claims)
    channels = await service.get_job_publish_channels(id, company_id=company_id)
    return APIResponse[list[JobPublishResponse]](
        success=True,
        message="Job publish channels retrieved successfully.",
        data=channels,
        errors=None,
    )


@router.post(
    "/{id}/publish",
    response_model=APIResponse[JobPublishResponse],
    summary="Publish job on a channel",
)
async def publish_job(
    id: uuid.UUID,
    payload: JobPublishRequest,
    request: Request,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[JobPublishResponse]:
    """Publish a job posting to a specific channel."""
    company_id = _extract_company_id(claims)
    existing_job = await service.repo.get_job_by_id(id, company_id=company_id)
    if (
        company_id is not None
        and payload.is_active
        and existing_job is not None
        and str(existing_job.status or "").upper() not in {"OPEN", "ACTIVE", "PUBLISHED"}
        and getattr(service, "session", None) is not None
    ):
        from app.services.entitlement_service import assert_feature_enabled
        await assert_feature_enabled(service.session, company_id, "recruitment")
    chan = await service.publish_job_channel(id, payload.channel_name, payload.is_active, company_id=company_id)
    
    # Sync job status based on active channels
    from app.models.recruitment import JobPublishChannel
    from sqlalchemy import select, and_
    
    stmt = select(JobPublishChannel).where(
        and_(JobPublishChannel.job_id == id, JobPublishChannel.is_active == True)
    )
    res = await db.execute(stmt)
    active_chans = res.scalars().all()
    
    job = await service.repo.get_job_by_id(id, company_id=company_id)
    if job:
        if active_chans and job.status != "PUBLISHED":
            await service.update_job_status(id, "PUBLISHED", company_id=company_id)
        elif not active_chans and job.status == "PUBLISHED":
            await service.update_job_status(id, "DRAFT", company_id=company_id)

    # Log audit entry
    ip_address = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")
    user_email = claims.get("email")
    user_id = uuid.UUID(claims["sub"])
    audit = AuditLog(
        user_id=user_id,
        action="PUBLISHED_JOB",
        email=user_email,
        ip_address=ip_address,
        user_agent=user_agent,
        details=f"Channel: {payload.channel_name} status updated to {payload.is_active} for Job ID: {id}",
    )
    db.add(audit)
    await db.commit()

    return APIResponse[JobPublishResponse](
        success=True,
        message=f"Job published to {payload.channel_name} successfully." if payload.is_active else f"Job unpublished from {payload.channel_name} successfully.",
        data=chan,
        errors=None,
    )


@router.post(
    "/{id}/approve",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobResponse],
    summary="Approve a draft job posting",
)
async def approve_job(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[JobResponse]:
    """Transition a DRAFT job posting to APPROVED."""
    company_id = _extract_company_id(claims)
    job = await service.update_job_status(id, "APPROVED", company_id=company_id)
    return APIResponse[JobResponse](
        success=True,
        message="Job posting approved successfully.",
        data=job,
        errors=None,
    )


@router.post(
    "/{id}/close",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobResponse],
    summary="Close job posting",
)
async def close_job(
    id: uuid.UUID,
    request: Request,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[JobResponse]:
    """Transition job status to CLOSED and deactivate publish links."""
    company_id = _extract_company_id(claims)
    await service.close_job_position(id, company_id=company_id)
    job = await service.repo.get_job_by_id(id, company_id=company_id)
    
    # Log audit entry
    ip_address = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")
    user_email = claims.get("email")
    user_id = uuid.UUID(claims["sub"])
    audit = AuditLog(
        user_id=user_id,
        action="CLOSED_JOB",
        email=user_email,
        ip_address=ip_address,
        user_agent=user_agent,
        details=f"Closed Job ID: {id}",
    )
    db.add(audit)
    await db.commit()

    return APIResponse[JobResponse](
        success=True,
        message="Job posting closed successfully.",
        data=JobResponse.model_validate(job),
        errors=None,
    )

@router.post(
    "/{id}/draft",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobResponse],
    summary="Draft job posting",
)
async def draft_job(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[JobResponse]:
    """Transition job status to DRAFT."""
    company_id = _extract_company_id(claims)
    job = await service.update_job_status(id, "DRAFT", company_id=company_id)
    return APIResponse[JobResponse](
        success=True,
        message="Job posting set to draft successfully.",
        data=job,
        errors=None,
    )


class JobStatusUpdateRequest(BaseModel):
    status: str


@router.patch(
    "/{id}/status",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobResponse],
    summary="Update job status",
)
async def patch_job_status(
    id: uuid.UUID,
    payload: JobStatusUpdateRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[JobResponse]:
    """Update job status (DRAFT, PUBLISHED, CLOSED)."""
    company_id = _extract_company_id(claims)
    raw_status = payload.status.upper()
    valid_status = "PUBLISHED" if raw_status in {"OPEN", "ACTIVE"} else raw_status
    job = await service.update_job_status(id, valid_status, company_id=company_id)
    return APIResponse[JobResponse](
        success=True,
        message=f"Job posting status updated to {valid_status} successfully.",
        data=job,
        errors=None,
    )


from pydantic import BaseModel, Field, field_validator, model_validator


async def check_ai_jd_rate_limit(
    request: Request,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
) -> dict:
    """Enforce authenticated user + tenant rate limits for AI JD generation and refinement."""
    from app.core.rate_limiter import rate_limit_check, rate_limit_tenant_check

    # Ensure downstream rate_limiter._get_client_key uses authenticated user_id
    if hasattr(request, "state"):
        request.state.user_claims = claims
    await rate_limit_check("ai_jd_generation", request, limit=25, window_seconds=60, fail_open=False)
    company_id = claims.get("company_id") if isinstance(claims, dict) else None
    if company_id:
        await rate_limit_tenant_check("ai_jd_generation", request, str(company_id), limit=60, window_seconds=60)
    return claims


async def _extract_company_context(db: AsyncSession, claims: dict) -> dict | None:
    from app.services.jd_normalizer import extract_authorized_company_context

    return await extract_authorized_company_context(db, claims)


@router.post(
    "/{id}/duplicate",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[JobResponse],
    summary="Duplicate a job posting",
)
async def duplicate_job(
    id: uuid.UUID,
    payload: JobDuplicateRequest,
    request: Request,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[JobResponse]:
    """Duplicate an existing job posting with optional overrides."""
    user_id = uuid.UUID(claims["sub"])
    company_id = _extract_company_id(claims)
    job = await service.duplicate_job_custom(user_id, id, payload, company_id=company_id)
    
    # Log audit entry
    ip_address = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")
    user_email = claims.get("email")
    audit = AuditLog(
        user_id=user_id,
        action="DUPLICATED_JOB",
        email=user_email,
        ip_address=ip_address,
        user_agent=user_agent,
        details=f"Duplicated Job ID: {id} to new Job ID: {job.id}",
    )
    db.add(audit)
    await db.commit()

    return APIResponse[JobResponse](
        success=True,
        message="Job posting duplicated successfully.",
        data=job,
        errors=None,
    )


@router.post(
    "/generate-description",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobDescriptionStructuredResponse],
    dependencies=[Depends(check_ai_jd_rate_limit)],
    summary="Generate AI job description",
)
async def generate_description(
    payload: JobDescriptionStructuredRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[JobDescriptionStructuredResponse]:
    """Generate a structured, role-specific job description using AI."""
    from app.services.entitlement_service import assert_ai_quota, increment_ai_usage
    from app.services.jd_generator_service import get_jd_generator_service
    import logging
    import time
    company_id = _extract_company_id(claims)
    if company_id is not None:
        await assert_ai_quota(db, company_id, category="jd_generation")
    started = time.perf_counter()
    company_ctx = await _extract_company_context(db, claims)
    logging.getLogger(__name__).info("ai_jd_stage stage=organization_lookup duration_ms=%.1f", (time.perf_counter() - started) * 1000)
    generator = get_jd_generator_service()
    structured_jd = await generator.generate_structured_jd(payload, company_ctx)
    if company_id is not None and not structured_jd.metadata.get("fallback_activated"):
        await increment_ai_usage(db, company_id, delta=1, category="jd_generation")
        await db.commit()
    logging.getLogger(__name__).info("ai_jd_stage stage=response_build duration_ms=%.1f", (time.perf_counter() - started) * 1000)
    msg = (
        "AI generation unavailable; returned deterministic manual JD template."
        if structured_jd.metadata.get("fallback_activated")
        else "Job description generated successfully"
    )
    return APIResponse[JobDescriptionStructuredResponse](
        success=True,
        message=msg,
        data=structured_jd,
        errors=None,
    )


@router.post(
    "/manual-template",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobDescriptionStructuredResponse],
    dependencies=[Depends(check_ai_jd_rate_limit)],
    summary="Build deterministic manual job description template",
)
async def build_manual_job_description_template(
    payload: JobDescriptionStructuredRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[JobDescriptionStructuredResponse]:
    """Return an explicitly non-AI, recruiter-editable manual JD template."""
    from app.services.jd_generator_service import get_jd_generator_service

    company_ctx = await _extract_company_context(db, claims)
    tpl = get_jd_generator_service().build_manual_jd_template(payload, company_ctx)
    return APIResponse[JobDescriptionStructuredResponse](
        success=True,
        message="Manual job description template generated successfully",
        data=JobDescriptionStructuredResponse(**tpl),
        errors=None,
    )


class JobAiAutofillRequest(BaseModel):
    title: str = Field(..., min_length=2, description="Job title is required")
    experience: str | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    currency: str | None = "USD"
    department: str | None = None
    location: str | None = None
    employment_type: str | None = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str) -> str:
        cleaned = v.strip() if v else ""
        if not cleaned:
            raise ValueError("Job title cannot be empty or blank whitespace.")
        return cleaned


class JobAiAutofillResponse(BaseModel):
    department: str
    employment_type: str
    location: str
    work_mode: str
    vacancies: int
    skills: list[str]
    description: str
    responsibilities: list[str]
    requirements: list[str]
    benefits: list[str]


@router.post(
    "/ai-autofill",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobAiAutofillResponse],
    dependencies=[Depends(check_ai_jd_rate_limit)],
    summary="One-click AI Auto-fill for Create Job",
)
async def ai_autofill(
    payload: JobAiAutofillRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
) -> APIResponse[JobAiAutofillResponse]:
    """Auto-fill job posting fields using local Ollama LLM. Admin and HR only."""
    from app.services.recruitment_ai_service import RecruitmentAIService
    ai_service = RecruitmentAIService.get_instance()
    autofill_data = await ai_service.get_or_generate_autofill(
        title=payload.title,
        experience=payload.experience,
        salary_min=payload.salary_min,
        salary_max=payload.salary_max,
        currency=payload.currency,
    )
    return APIResponse[JobAiAutofillResponse](
        success=True,
        message="Job description generated successfully",
        data=JobAiAutofillResponse(**autofill_data),
        errors=None,
    )


class JobDescriptionModifyRequest(BaseModel):
    current_description: str | dict = Field(..., alias="current_jd", description="Current JD text or dict")
    action: str = Field("improve", description="improve, expand, shorten, professional, startup, technical, custom")
    custom_instruction: str | None = None

    @model_validator(mode="before")
    @classmethod
    def coerce_payload(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if "current_jd" in d and "current_description" not in d:
            d["current_description"] = d["current_jd"]
        elif "current_description" in d and "current_jd" not in d:
            d["current_jd"] = d["current_description"]
        return d


@router.post(
    "/modify-description",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Any],
    dependencies=[Depends(check_ai_jd_rate_limit)],
    summary="Modify AI job description",
)
async def modify_description(
    payload: JobDescriptionModifyRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Any]:
    """Modify the job description using multi-provider AI (improve, expand, shorten, professional, concise, detailed, fresher-friendly, senior-level, technical, custom)."""
    from app.services.entitlement_service import assert_ai_quota, increment_ai_usage
    from app.services.jd_generator_service import get_jd_generator_service
    company_id = _extract_company_id(claims)
    if company_id is not None:
        await assert_ai_quota(db, company_id, category="jd_generation")
    generator = get_jd_generator_service()
    modified = await generator.modify_job_description(
        current_jd=payload.current_description,
        action=payload.action,
        custom_instruction=payload.custom_instruction,
    )
    if company_id is not None:
        await increment_ai_usage(db, company_id, delta=1, category="jd_generation")
        await db.commit()
    return APIResponse[Any](
        success=True,
        message=f"Job description modified successfully via {payload.action} action.",
        data=modified,
        errors=None,
    )


@router.get(
    "/{id}/sourcing-link",
    summary="Get or auto-generate unique sourcing link",
)
async def get_sourcing_link(
    id: uuid.UUID,
    request: Request,
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Retrieve or automatically generate a unique sourcing link."""
    company_id = _extract_company_id(claims)
    link, unique_key = await service.get_or_create_sourcing_link(id, company_id=company_id)
    
    # Log audit entry
    ip_address = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")
    user_email = claims.get("email")
    user_id = uuid.UUID(claims["sub"])
    audit = AuditLog(
        user_id=user_id,
        company_id=company_id,
        action="COPIED_LINK",
        email=user_email,
        ip_address=ip_address,
        user_agent=user_agent,
        entity_type="Job",
        entity_id=str(id),
        details=f"Copied sourcing link for Job ID: {id}",
    )
    db.add(audit)
    await db.commit()

    return {
        "url": link,
        "apply_url": link,
        "unique_key": unique_key,
    }


@router.get(
    "/{id}/qr",
    summary="Generate QR code for the job application URL",
)
async def generate_qr(
    id: uuid.UUID,
    request: Request,
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Generate real scannable PNG (base64 data URL) and SVG QR codes for the job public application URL."""
    company_id = _extract_company_id(claims)
    job = await service.repo.get_job_by_id(id, company_id=company_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    apply_url, unique_key = await service.get_or_create_sourcing_link(id, company_id=company_id)

    import base64
    import io
    import qrcode
    import qrcode.image.svg

    # Generate PNG in memory (no broken unmounted static path dependencies)
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(apply_url)
    qr.make(fit=True)
    img_png = qr.make_image(fill_color="black", back_color="white")
    png_buf = io.BytesIO()
    img_png.save(png_buf, format="PNG")
    png_b64 = base64.b64encode(png_buf.getvalue()).decode("ascii")

    # Generate SVG in memory
    factory = qrcode.image.svg.SvgPathImage
    img_svg = qrcode.make(apply_url, image_factory=factory)
    svg_buf = io.BytesIO()
    img_svg.save(svg_buf)
    svg_markup = svg_buf.getvalue().decode("utf-8")

    # Log audit entry
    ip_address = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")
    user_email = claims.get("email")
    user_id = uuid.UUID(claims["sub"])
    audit = AuditLog(
        user_id=user_id,
        company_id=company_id,
        action="GENERATED_QR",
        email=user_email,
        ip_address=ip_address,
        user_agent=user_agent,
        entity_type="Job",
        entity_id=str(id),
        details=f"Generated Job QR Code for Job ID: {id}",
    )
    db.add(audit)
    await db.commit()

    return {
        "apply_url": apply_url,
        "unique_key": unique_key,
        "qr_data_url": f"data:image/png;base64,{png_b64}",
        "qr_svg": svg_markup,
    }


@router.get(
    "/{id}/applicants/export",
    summary="Export job applicants report",
)
async def export_applicants(
    id: uuid.UUID,
    request: Request,
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    format: str = Query("csv", description="Format (csv, excel, pdf)"),
    filter: str = Query("all", description="Filter stage (all, shortlisted, interviewed, rejected, selected)"),
):
    """Export the list of applicants for a job posting within caller's organization."""
    from app.models.recruitment import Application
    from sqlalchemy import select
    
    company_id = _extract_company_id(claims)
    job = await service.repo.get_job_by_id(id, company_id=company_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    query = select(Application).where(Application.job_id == id)
    stage_filter = filter.lower()
    if stage_filter == "shortlisted":
        query = query.where(Application.status.in_(["SHORTLISTED", "shortlisted", "assessment", "interview", "technical", "hr"]))
    elif stage_filter == "interviewed":
        query = query.where(Application.status.in_(["INTERVIEWED", "interviewed", "interview", "technical"]))
    elif stage_filter == "rejected":
        query = query.where(Application.status.in_(["REJECTED", "rejected"]))
    elif stage_filter == "selected":
        query = query.where(Application.status.in_(["SELECTED", "selected", "hired", "HIRED"]))

    res = await db.execute(query)
    apps = res.scalars().all()

    # Log audit entry
    ip_address = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")
    user_email = claims.get("email")
    user_id = uuid.UUID(claims["sub"])
    audit = AuditLog(
        user_id=user_id,
        company_id=company_id,
        action="DOWNLOADED_APPLICANTS",
        email=user_email,
        ip_address=ip_address,
        user_agent=user_agent,
        entity_type="Job",
        entity_id=str(id),
        details=f"Exported applicants for Job ID: {id} in {format.upper()} format. Filter: {stage_filter}.",
    )
    db.add(audit)
    await db.commit()

    import io
    if format.lower() == "csv":
        import csv
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["Name", "Email", "Phone", "Location", "Experience (Years)", "Status", "Applied Date"])
        for app in apps:
            writer.writerow([
                f"{app.first_name} {app.last_name}",
                app.email,
                app.phone,
                f"{app.city}, {app.country}",
                float(app.experience_years),
                app.status,
                app.created_at.strftime("%Y-%m-%d") if app.created_at else ""
            ])
        return Response(
            content=output.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename=job_{id}_applicants.csv"}
        )

    elif format.lower() == "excel":
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Applicants"
        
        # Headers
        headers = ["Name", "Email", "Phone", "Location", "Experience (Years)", "Status", "Applied Date"]
        ws.append(headers)
        
        for app in apps:
            ws.append([
                f"{app.first_name} {app.last_name}",
                app.email,
                app.phone,
                f"{app.city}, {app.country}",
                float(app.experience_years),
                app.status,
                app.created_at.strftime("%Y-%m-%d") if app.created_at else ""
            ])
            
        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return Response(
            content=buffer.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename=job_{id}_applicants.xlsx"}
        )

    elif format.lower() == "pdf":
        from reportlab.lib.pagesizes import letter, landscape
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib import colors

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=landscape(letter), rightMargin=30, leftMargin=30, topMargin=30, bottomMargin=30)
        elements = []

        styles = getSampleStyleSheet()
        title_style = ParagraphStyle(
            'TitleStyle',
            parent=styles['Heading1'],
            fontSize=16,
            spaceAfter=15,
            textColor=colors.HexColor("#1E293B")
        )
        elements.append(Paragraph(f"Applicants Report - {job.title}", title_style))
        elements.append(Spacer(1, 10))

        data = [["Name", "Email", "Phone", "Location", "Exp (Yrs)", "Status", "Applied Date"]]
        for app in apps:
            data.append([
                f"{app.first_name} {app.last_name}",
                app.email,
                app.phone,
                f"{app.city}, {app.country}",
                str(app.experience_years),
                app.status,
                app.created_at.strftime("%Y-%m-%d") if app.created_at else ""
            ])

        t = Table(data)
        t.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.HexColor("#1E293B")),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 10),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 6),
            ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
            ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 1), (-1, -1), 9),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        elements.append(t)
        doc.build(elements)
        buffer.seek(0)
        return Response(
            content=buffer.getvalue(),
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename=job_{id}_applicants.pdf"}
        )

    else:
        raise HTTPException(status_code=400, detail="Invalid format. Supported formats: csv, excel, pdf")


