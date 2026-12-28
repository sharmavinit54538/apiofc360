"""AI Resume Screening & ATS Matching API endpoints."""

import uuid
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.jobs import check_ai_jd_rate_limit
from app.core.exceptions import AppException
from app.core.rate_limiter import rate_limiter
from app.core.rbac import reject_super_admin_operational_access, require_recruitment_reader, require_recruitment_writer
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.schemas.ai_resume import (
    CandidateATSAnalysisResponse,
    CandidateJobMatchDetailResponse,
    CandidateListItemSchema,
    CandidateProfileDetailResponse,
    CandidateScreeningResponse,
    JobMatchRequest,
    JobMatchResponse,
    ResumeParseDirectRequest,
)
from app.schemas.auth import APIResponse
from app.schemas.recruitment import (
    JobDescriptionStructuredRequest,
    JobDescriptionStructuredResponse,
    JobDescriptionModifyStructuredRequest,
    RecruitmentCompanyConfigResponse,
)
from app.services.ai_screening_pipeline_service import AIScreeningPipelineService
from app.services.recruitment_company_config import get_authorized_company_config

router = APIRouter(prefix="/recruitment", tags=["AI Resume Screening & ATS Matching"])


def _require_tenant_company_id(claims: dict | None) -> uuid.UUID:
    reject_super_admin_operational_access(claims)
    raw = claims.get("company_id") if isinstance(claims, dict) else None
    if not raw:
        raise AppException(
            message="Tenant company context is required.",
            code="COMPANY_CONTEXT_REQUIRED",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError) as exc:
        raise AppException(
            message="Invalid tenant company context in token.",
            code="INVALID_COMPANY_ID",
            status_code=status.HTTP_403_FORBIDDEN,
        ) from exc


@router.get(
    "/company-config",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[RecruitmentCompanyConfigResponse],
    summary="Get authorized organization master data for Recruitment",
)
async def get_recruitment_company_config(
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[RecruitmentCompanyConfigResponse]:
    """Return authorized organization name, office locations, branches, departments, designations, hiring managers, and employment types."""
    company_id = _require_tenant_company_id(claims)
    cfg = await get_authorized_company_config(db, company_id)
    return APIResponse[RecruitmentCompanyConfigResponse](
        success=True,
        message="Organization recruitment configuration retrieved successfully.",
        data=RecruitmentCompanyConfigResponse(**cfg),
        errors=None,
    )


async def get_pipeline_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AIScreeningPipelineService:
    return AIScreeningPipelineService(session=session)


async def check_resume_upload_rate_limit(request: Request) -> None:
    """Rate limit for resume upload endpoint: 10 requests per minute per user/IP."""
    allowed, retry_after, _ = await rate_limiter.check_custom_rate_limit(
        request, scope="recruitment_resume_upload", limit=10, window_seconds=60
    )
    if not allowed:
        from app.core.rate_limiter import RateLimitExceeded
        raise RateLimitExceeded(
            detail=f"Too many resume upload attempts. Please try again in {retry_after} seconds.",
            retry_after=retry_after,
        )


@router.post(
    "/resume/upload",
    status_code=status.HTTP_201_CREATED,
    response_model=CandidateScreeningResponse,
    summary="Upload resume for automated AI screening & ATS matching",
    dependencies=[Depends(check_resume_upload_rate_limit)],
)
@router.post(
    "/resumes/upload",
    status_code=status.HTTP_201_CREATED,
    response_model=CandidateScreeningResponse,
    summary="Upload resume for automated AI screening & ATS matching (plural alias)",
    dependencies=[Depends(check_resume_upload_rate_limit)],
)
async def upload_and_screen_resume(
    file: UploadFile,
    job_id: uuid.UUID | None = Form(None, description="Optional target Job ID for ATS matching"),
    claims: Annotated[dict, Depends(require_recruitment_writer)] = None,
    service: Annotated[AIScreeningPipelineService, Depends(get_pipeline_service)] = None,
) -> CandidateScreeningResponse:
    """Upload resume (PDF, DOCX, DOC, TXT, PNG, JPG, JPEG), extract text, parse, clean, run quality & duplicate detection, compute ATS score, generate AI insights, and save structured records."""
    company_id = _require_tenant_company_id(claims)
    user_id_raw = claims.get("sub") if claims else None
    user_id = uuid.UUID(str(user_id_raw)) if user_id_raw else None

    return await service.process_resume_upload(
        file=file,
        job_id=job_id,
        company_id=company_id,
        uploaded_by=user_id,
    )


@router.post(
    "/resumes/parse",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Direct raw resume text parsing & dry-run analysis",
)
async def parse_resume_direct(
    payload: ResumeParseDirectRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[AIScreeningPipelineService, Depends(get_pipeline_service)],
) -> APIResponse[dict]:
    """Directly parse raw resume text and return structured candidate profile, skills, and ATS analysis."""
    company_id = _require_tenant_company_id(claims)

    result = await service.parse_resume_direct(
        raw_text=payload.raw_text or "",
        job_id=payload.job_id,
        company_id=company_id,
    )
    return APIResponse[dict](
        success=True,
        message="Resume parsed successfully.",
        data=result,
        errors=None,
    )


@router.get(
    "/candidates",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="List all parsed candidates",
)
async def list_parsed_candidates(
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    service: Annotated[AIScreeningPipelineService, Depends(get_pipeline_service)],
    search: str | None = Query(None, description="Search candidate name, email, or designation"),
    status_filter: str | None = Query(None, alias="status", description="Filter status (COMPLETED, PENDING, FAILED)"),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
) -> APIResponse[dict]:
    """Retrieve paginated list of candidate profiles scoped strictly to caller's tenant."""
    company_id = _require_tenant_company_id(claims)

    offset = (page - 1) * limit
    candidates, total = await service.repo.list_candidates(
        search=search,
        status_filter=status_filter,
        limit=limit,
        offset=offset,
        company_id=company_id,
    )

    items = [CandidateListItemSchema.model_validate(c).model_dump(mode="json") for c in candidates]
    return APIResponse[dict](
        success=True,
        message="Candidate list retrieved successfully.",
        data={
            "items": items,
            "total": total,
            "page": page,
            "limit": limit,
        },
        errors=None,
    )


@router.get(
    "/candidates/{candidate_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CandidateProfileDetailResponse],
    summary="Get complete candidate profile",
)
async def get_candidate_profile(
    candidate_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    service: Annotated[AIScreeningPipelineService, Depends(get_pipeline_service)],
) -> APIResponse[CandidateProfileDetailResponse]:
    """Retrieve structured candidate resume, experience breakdown, education, skills, projects, certifications, ATS scores, and AI insights."""
    company_id = _require_tenant_company_id(claims)
    profile_data = await service.get_candidate_profile_full(candidate_id, company_id=company_id)
    return APIResponse[CandidateProfileDetailResponse](
        success=True,
        message="Candidate profile details retrieved successfully.",
        data=CandidateProfileDetailResponse.model_validate(profile_data),
        errors=None,
    )


@router.get(
    "/candidates/{candidate_id}/ats",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CandidateATSAnalysisResponse],
    summary="Get candidate ATS score breakdown & AI insights",
)
async def get_candidate_ats_analysis(
    candidate_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_recruitment_reader)],
    service: Annotated[AIScreeningPipelineService, Depends(get_pipeline_service)],
) -> APIResponse[CandidateATSAnalysisResponse]:
    """Retrieve candidate ATS score breakdown, matched/missing skills, hiring recommendation, and interview questions."""
    company_id = _require_tenant_company_id(claims)
    ats_data = await service.get_candidate_ats_analysis(candidate_id, company_id=company_id)
    return APIResponse[CandidateATSAnalysisResponse](
        success=True,
        message="Candidate ATS analysis retrieved successfully.",
        data=CandidateATSAnalysisResponse.model_validate(ats_data),
        errors=None,
    )


@router.post(
    "/candidates/{candidate_id}/match/{job_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CandidateJobMatchDetailResponse],
    summary="Match a specific candidate against a target job description",
)
async def match_candidate_against_job(
    candidate_id: uuid.UUID,
    job_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[AIScreeningPipelineService, Depends(get_pipeline_service)],
) -> APIResponse[CandidateJobMatchDetailResponse]:
    """Match candidate against target job and calculate multi-dimensional scores and recommendations."""
    company_id = _require_tenant_company_id(claims)
    result = await service.match_candidate_for_job(candidate_id=candidate_id, job_id=job_id, company_id=company_id)
    return APIResponse[CandidateJobMatchDetailResponse](
        success=True,
        message="Candidate matched against job successfully.",
        data=CandidateJobMatchDetailResponse.model_validate(result),
        errors=None,
    )


@router.post(
    "/jobs/{job_id}/match",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobMatchResponse],
    summary="Recalculate ATS scores & rankings for all candidates against job description",
)
async def match_candidates_for_job(
    job_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    service: Annotated[AIScreeningPipelineService, Depends(get_pipeline_service)],
) -> APIResponse[JobMatchResponse]:
    """Recalculate ATS score, ranking, and matched/missing skills for all applicants against the selected Job Description."""
    company_id = _require_tenant_company_id(claims)
    result = await service.match_job_candidates(job_id, company_id=company_id)
    return APIResponse[JobMatchResponse](
        success=True,
        message="Job candidates matched and ranked successfully.",
        data=JobMatchResponse.model_validate(result),
        errors=None,
    )


@router.post(
    "/jobs/generate-description",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobDescriptionStructuredResponse],
    dependencies=[Depends(check_ai_jd_rate_limit)],
    summary="Generate AI structured job description under recruitment prefix",
)
async def generate_recruitment_job_description(
    payload: JobDescriptionStructuredRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    request: Request,
) -> Any:
    """Generate a structured, role-specific job description using AI."""
    from app.services.entitlement_service import assert_ai_quota, increment_ai_usage
    from app.services.jd_generator_service import get_jd_generator_service
    from app.services.jd_normalizer import extract_authorized_company_context
    import logging
    import time

    company_id = None
    if claims.get("company_id"):
        try:
            company_id = uuid.UUID(str(claims["company_id"]))
        except (ValueError, TypeError):
            company_id = None
    if company_id is not None:
        await assert_ai_quota(db, company_id, category="jd_generation")

    started = time.perf_counter()
    company_ctx = await extract_authorized_company_context(db, claims)
    logging.getLogger(__name__).info("ai_jd_stage stage=organization_lookup duration_ms=%.1f", (time.perf_counter() - started) * 1000)
    if "respond-async" in request.headers.get("Prefer", ""):
        from app.services.jd_generation_jobs import submit_jd_job
        accepted = await submit_jd_job(payload, company_ctx, claims)
        if company_id is not None:
            await increment_ai_usage(db, company_id, delta=1, category="jd_generation")
            await db.commit()
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={"success": True, "message": "JD generation queued", "data": accepted, "errors": None},
        )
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
    "/jobs/manual-template",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[JobDescriptionStructuredResponse],
    dependencies=[Depends(check_ai_jd_rate_limit)],
    summary="Build deterministic manual JD template under recruitment prefix",
)
async def build_recruitment_manual_jd_template(
    payload: JobDescriptionStructuredRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[JobDescriptionStructuredResponse]:
    """Return an explicitly non-AI, recruiter-editable manual JD template."""
    from app.services.jd_generator_service import get_jd_generator_service
    from app.services.jd_normalizer import extract_authorized_company_context

    company_ctx = await extract_authorized_company_context(db, claims)
    tpl = get_jd_generator_service().build_manual_jd_template(payload, company_ctx)
    return APIResponse[JobDescriptionStructuredResponse](
        success=True,
        message="Manual job description template generated successfully",
        data=JobDescriptionStructuredResponse(**tpl),
        errors=None,
    )


@router.get("/jobs/generate-description/{job_id}", response_model=APIResponse[Any])
async def get_recruitment_jd_generation_job(
    job_id: str,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
) -> APIResponse[Any]:
    from app.services.jd_generation_jobs import get_owned_jd_job
    return APIResponse[Any](success=True, message="JD generation status", data=await get_owned_jd_job(job_id, claims), errors=None)


@router.delete("/jobs/generate-description/{job_id}", response_model=APIResponse[Any])
async def cancel_recruitment_jd_generation_job(
    job_id: str,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
) -> APIResponse[Any]:
    from app.services.jd_generation_jobs import cancel_owned_jd_job
    return APIResponse[Any](success=True, message="JD generation cancelled", data=await cancel_owned_jd_job(job_id, claims), errors=None)


@router.post(
    "/jobs/modify-description",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[Any],
    dependencies=[Depends(check_ai_jd_rate_limit)],
    summary="Modify AI structured job description under recruitment prefix",
)
async def modify_recruitment_job_description(
    payload: JobDescriptionModifyStructuredRequest,
    claims: Annotated[dict, Depends(require_recruitment_writer)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[Any]:
    """Modify or refine job description using multi-provider AI."""
    from app.services.entitlement_service import assert_ai_quota, increment_ai_usage
    from app.services.jd_generator_service import get_jd_generator_service
    company_id = None
    if claims.get("company_id"):
        try:
            company_id = uuid.UUID(str(claims["company_id"]))
        except (ValueError, TypeError):
            company_id = None
    if company_id is not None:
        await assert_ai_quota(db, company_id, category="jd_generation")
    generator = get_jd_generator_service()
    modified = await generator.modify_job_description(
        current_jd=payload.current_jd,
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




# ---------------------------------------------------------------------------
# Batch 6: Naukri / LinkedIn provider sync and signed candidate ingestion
# ---------------------------------------------------------------------------
from fastapi import Header
from pydantic import BaseModel, Field
from app.api.v2.enterprise_dependencies import (
    company_id as _tenant_id, ok as _ok, require_admin as _require_admin,
    require_manager as _require_manager, translate as _translate,
)
from app.services.recruitment_service import RecruitmentIntegrationService


class ProviderConnectionRequest(BaseModel):
    api_base_url: str
    api_token: str | None = None
    webhook_secret: str = Field(min_length=16)


@router.post("/integrations/{provider}/connections", status_code=201)
async def configure_recruitment_provider(provider: str, body: ProviderConnectionRequest, claims: Annotated[dict, Depends(require_recruitment_writer)], db: Annotated[AsyncSession, Depends(get_db_session)]):
    try:
        connection = await RecruitmentIntegrationService(db).configure_integration(
            company_id=_require_tenant_company_id(claims), provider=provider, **body.model_dump(),
        )
        return _ok({"id": str(connection.id), "provider": connection.provider, "is_active": connection.is_active})
    except ValueError as exc:
        _translate(exc)


@router.post("/integrations/{provider}/jobs/{job_id}/sync")
async def sync_recruitment_job(provider: str, job_id: uuid.UUID, claims: Annotated[dict, Depends(require_recruitment_writer)], db: Annotated[AsyncSession, Depends(get_db_session)]):
    try:
        sync = await RecruitmentIntegrationService(db).sync_job(job_id, company_id=_require_tenant_company_id(claims), provider=provider)
        return _ok({"id": str(sync.id), "external_job_id": sync.external_job_id, "status": sync.status})
    except (ValueError, LookupError) as exc:
        _translate(exc)


@router.post("/integrations/{tenant_id}/webhooks/{provider}")
async def recruitment_provider_webhook(
    tenant_id: uuid.UUID, provider: str, request: Request,
    signature: Annotated[str | None, Header(alias="X-Recruitment-Signature")] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
):
    try:
        result = await RecruitmentIntegrationService(db).ingest_candidate_webhook(
            company_id=tenant_id, provider=provider, raw_body=await request.body(), signature=signature,
        )
        return _ok(result, "Candidate webhook processed")
    except (ValueError, LookupError, PermissionError) as exc:
        _translate(exc)


@router.get("/integrations/analytics")
async def recruitment_source_analytics(claims: Annotated[dict, Depends(require_recruitment_reader)], db: Annotated[AsyncSession, Depends(get_db_session)]):
    return _ok(await RecruitmentIntegrationService(db).source_analytics(company_id=_require_tenant_company_id(claims)))
