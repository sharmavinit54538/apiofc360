"""Public Career Portal API routes."""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse

from app.core.rate_limiter import rate_limit_check
from app.schemas.auth import APIResponse
from app.schemas.recruitment import (
    ApplicationCreate,
    ApplicationResponse,
    CareerPortalJobDetail,
)
from app.services.recruitment_service import RecruitmentService, get_recruitment_service

router = APIRouter(prefix="/public/careers", tags=["Public Career Portal"])


async def check_public_apply_rate_limit(request: Request) -> None:
    """Protect public job application endpoints against automated spam submissions."""
    await rate_limit_check("public_job_apply", request, limit=15, window_seconds=60)


def _parse_skills_param(raw: str | None) -> list[str]:
    if not raw:
        return []
    text = raw.strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(s).strip() for s in parsed if str(s).strip()]
        except ValueError:
            pass
    return [s.strip() for s in text.split(",") if s.strip()]


def _build_application_payload(
    *,
    first_name: str | None,
    last_name: str,
    full_name: str | None,
    email: str,
    phone: str,
    country: str,
    state: str,
    city: str,
    current_location: str | None,
    skills: str | None,
    referral_code: str | None,
    current_company: str | None,
    current_designation: str | None,
    current_ctc: float | None,
    expected_ctc: float | None,
    notice_period: str | None,
    highest_qualification: str | None,
    experience_years: float,
    is_fresher: bool | None,
    linkedin_url: str | None,
    portfolio_url: str | None,
    cover_letter: str | None,
    declaration_checked: bool | None,
    privacy_consent: bool | None,
) -> ApplicationCreate:
    resolved_first = (first_name or "").strip()
    resolved_last = (last_name or "").strip()
    if not resolved_first and full_name:
        parts = full_name.strip().split(None, 1)
        resolved_first = parts[0] if parts else ""
        if not resolved_last and len(parts) > 1:
            resolved_last = parts[1]
    consent = (
        declaration_checked
        if declaration_checked is not None
        else (privacy_consent if privacy_consent is not None else False)
    )
    return ApplicationCreate(
        first_name=resolved_first,
        last_name=resolved_last,
        full_name=full_name,
        email=email,
        phone=phone,
        country=country,
        state=state,
        city=city,
        current_location=current_location,
        skills=_parse_skills_param(skills),
        referral_code=referral_code.strip() if referral_code and referral_code.strip() else None,
        current_company=current_company,
        current_designation=current_designation,
        current_ctc=current_ctc,
        expected_ctc=expected_ctc,
        notice_period=notice_period,
        highest_qualification=highest_qualification,
        experience_years=experience_years,
        is_fresher=is_fresher,
        linkedin_url=linkedin_url,
        portfolio_url=portfolio_url,
        cover_letter=cover_letter,
        declaration_checked=consent,
    )


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[CareerPortalJobDetail]],
    summary="List all published jobs for career portal",
)
async def list_published_jobs(
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[list[CareerPortalJobDetail]]:
    """Retrieve all active published job postings. Public / Unauthenticated."""
    jobs = await service.get_public_careers()
    return APIResponse[list[CareerPortalJobDetail]](
        success=True,
        message="Active jobs retrieved successfully.",
        data=jobs,
        errors=None,
    )


@router.get(
    "/search",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[CareerPortalJobDetail]],
    summary="Search career portal jobs",
)
async def search_jobs(
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    q: str = Query(..., description="Search query term"),
) -> APIResponse[list[CareerPortalJobDetail]]:
    """Search active job postings by title, department, or category. Public / Unauthenticated."""
    items = await service.get_public_careers(search=q)
    return APIResponse[list[CareerPortalJobDetail]](
        success=True,
        message="Search results retrieved successfully.",
        data=items,
        errors=None,
    )


@router.get(
    "/filter",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[CareerPortalJobDetail]],
    summary="Filter career portal jobs",
)
async def filter_jobs(
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    department: str | None = Query(None),
    location: str | None = Query(None),
    category: str | None = Query(None),
) -> APIResponse[list[CareerPortalJobDetail]]:
    """Filter active published jobs by department, category, or location. Public / Unauthenticated."""
    items = await service.get_public_careers(
        department=department,
        location=location,
        category=category,
    )
    return APIResponse[list[CareerPortalJobDetail]](
        success=True,
        message="Filtered results retrieved successfully.",
        data=items,
        errors=None,
    )


@router.get(
    "/logo/{slug_or_ukey}",
    status_code=status.HTTP_200_OK,
    summary="Get public company logo for a published job",
)
async def get_public_job_company_logo(
    slug_or_ukey: str,
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
):
    """Stream company logo for public job application pages without exposing tenant IDs."""
    logo_path = await service.get_public_company_logo_path(slug_or_ukey)
    if not logo_path or not logo_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company logo not found.")
    return FileResponse(logo_path)


@router.get(
    "/channel/{ukey}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CareerPortalJobDetail],
    summary="Get job detail by unique channel key",
)
@router.get(
    "/apply/{ukey}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CareerPortalJobDetail],
    summary="Get job detail by unique apply key",
)
async def get_job_by_ukey(
    ukey: str,
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[CareerPortalJobDetail]:
    """Retrieve sanitized details of a published job by unique key or slug. Public / Unauthenticated."""
    job = await service.get_job_by_ukey(ukey)
    return APIResponse[CareerPortalJobDetail](
        success=True,
        message="Job details retrieved successfully.",
        data=job,
        errors=None,
    )


@router.post(
    "/channel/{ukey}/apply",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[ApplicationResponse],
    dependencies=[Depends(check_public_apply_rate_limit)],
    summary="Apply for a job posting using unique channel key",
)
@router.post(
    "/apply/{ukey}",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[ApplicationResponse],
    dependencies=[Depends(check_public_apply_rate_limit)],
    summary="Apply for a job posting using unique apply URL key",
)
async def apply_to_job_by_ukey(
    ukey: str,
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    resume_file: UploadFile,
    first_name: str | None = Form(None),
    last_name: str = Form(""),
    full_name: str | None = Form(None),
    email: str = Form(...),
    phone: str = Form(...),
    country: str = Form(""),
    state: str = Form(""),
    city: str = Form(""),
    current_location: str | None = Form(None),
    skills: str | None = Form(None),
    referral_code: str | None = Form(None),
    current_company: str | None = Form(None),
    current_designation: str | None = Form(None),
    current_ctc: float | None = Form(None),
    expected_ctc: float | None = Form(None),
    notice_period: str | None = Form(None),
    highest_qualification: str | None = Form(None),
    experience_years: float = Form(0.0),
    is_fresher: bool | None = Form(None),
    linkedin_url: str | None = Form(None),
    portfolio_url: str | None = Form(None),
    cover_letter: str | None = Form(None),
    declaration_checked: bool | None = Form(None),
    privacy_consent: bool | None = Form(None),
) -> APIResponse[ApplicationResponse]:
    """Submit candidate application form and resume via unique channel key. PDF/DOCX <= 5MB."""
    payload = _build_application_payload(
        first_name=first_name,
        last_name=last_name,
        full_name=full_name,
        email=email,
        phone=phone,
        country=country,
        state=state,
        city=city,
        current_location=current_location,
        skills=skills,
        referral_code=referral_code,
        current_company=current_company,
        current_designation=current_designation,
        current_ctc=current_ctc,
        expected_ctc=expected_ctc,
        notice_period=notice_period,
        highest_qualification=highest_qualification,
        experience_years=experience_years,
        is_fresher=is_fresher,
        linkedin_url=linkedin_url,
        portfolio_url=portfolio_url,
        cover_letter=cover_letter,
        declaration_checked=declaration_checked,
        privacy_consent=privacy_consent,
    )
    app = await service.apply_to_job_by_ukey(ukey, payload, resume_file)
    return APIResponse[ApplicationResponse](
        success=True,
        message="Application submitted successfully.",
        data=app,
        errors=None,
    )


@router.get(
    "/{slug}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CareerPortalJobDetail],
    summary="Get job detail by slug",
)
async def get_job_by_slug(
    slug: str,
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
) -> APIResponse[CareerPortalJobDetail]:
    """Retrieve sanitized detail of a published job posting. Public / Unauthenticated."""
    job = await service.get_public_job_detail(slug)
    return APIResponse[CareerPortalJobDetail](
        success=True,
        message="Job details retrieved successfully.",
        data=job,
        errors=None,
    )


@router.post(
    "/{slug}/apply",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[ApplicationResponse],
    dependencies=[Depends(check_public_apply_rate_limit)],
    summary="Apply for a job posting by slug",
)
async def apply_to_job(
    slug: str,
    service: Annotated[RecruitmentService, Depends(get_recruitment_service)],
    resume_file: UploadFile,
    first_name: str | None = Form(None),
    last_name: str = Form(""),
    full_name: str | None = Form(None),
    email: str = Form(...),
    phone: str = Form(...),
    country: str = Form(""),
    state: str = Form(""),
    city: str = Form(""),
    current_location: str | None = Form(None),
    skills: str | None = Form(None),
    referral_code: str | None = Form(None),
    current_company: str | None = Form(None),
    current_designation: str | None = Form(None),
    current_ctc: float | None = Form(None),
    expected_ctc: float | None = Form(None),
    notice_period: str | None = Form(None),
    highest_qualification: str | None = Form(None),
    experience_years: float = Form(0.0),
    is_fresher: bool | None = Form(None),
    linkedin_url: str | None = Form(None),
    portfolio_url: str | None = Form(None),
    cover_letter: str | None = Form(None),
    declaration_checked: bool | None = Form(None),
    privacy_consent: bool | None = Form(None),
) -> APIResponse[ApplicationResponse]:
    """Submit candidate application form and resume. PDF/DOCX <= 5MB."""
    payload = _build_application_payload(
        first_name=first_name,
        last_name=last_name,
        full_name=full_name,
        email=email,
        phone=phone,
        country=country,
        state=state,
        city=city,
        current_location=current_location,
        skills=skills,
        referral_code=referral_code,
        current_company=current_company,
        current_designation=current_designation,
        current_ctc=current_ctc,
        expected_ctc=expected_ctc,
        notice_period=notice_period,
        highest_qualification=highest_qualification,
        experience_years=experience_years,
        is_fresher=is_fresher,
        linkedin_url=linkedin_url,
        portfolio_url=portfolio_url,
        cover_letter=cover_letter,
        declaration_checked=declaration_checked,
        privacy_consent=privacy_consent,
    )
    app = await service.apply_to_job(slug, payload, resume_file)
    return APIResponse[ApplicationResponse](
        success=True,
        message="Application submitted successfully.",
        data=app,
        errors=None,
    )
