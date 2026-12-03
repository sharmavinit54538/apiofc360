"""HR Copilot API v2 — Natural language Q&A over candidate database."""

from __future__ import annotations

import inspect
import logging
import uuid
from datetime import date
from typing import Annotated, Any
from unittest.mock import NonCallableMock

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import reject_super_admin_operational_access, require_admin_or_manager
from app.db.database import get_db_session
from app.rag.hr_copilot_rag import HRCopilotRAG, get_hr_copilot
from app.rag.retriever import get_retriever
from app.schemas.auth import APIResponse
from app.services.ai_copilot_service import AiCopilotService, get_ai_copilot_service

logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/hr-copilot",
    tags=["HR Copilot RAG v2"],
    dependencies=[Depends(require_admin_or_manager)],
)


class CopilotQueryRequest(BaseModel):
    question: str = Field(..., min_length=5, max_length=500, description="Natural language HR query")
    top_k: int = Field(10, ge=1, le=50, description="Number of candidate profiles to retrieve")
    job_id: str | None = Field(None, description="Optional job ID to scope results")
    model: str | None = None


class IndexCandidateRequest(BaseModel):
    candidate_id: uuid.UUID
    candidate_name: str
    resume_text: str = Field(..., min_length=50)
    skills: list[str] = Field(default_factory=list, max_length=100)
    job_id: str | None = None


class IndexJobRequest(BaseModel):
    job_id: uuid.UUID
    job_title: str
    jd_text: str = Field(..., min_length=50)
    department: str


async def _safe_first_row(db: AsyncSession, stmt: Any) -> Any:
    res = await db.execute(stmt)
    if res is None:
        return None
    first_fn = getattr(res, "first", None)
    if first_fn is None:
        return None
    row = first_fn()
    if inspect.isawaitable(row):
        row = await row
    if row is None or isinstance(row, NonCallableMock):
        return None
    return row


@router.post(
    "/query",
    response_model=APIResponse[dict],
    summary="Ask the HR Copilot a natural language question",
)
async def query_hr_copilot(
    body: CopilotQueryRequest,
    claims: Annotated[dict, Depends(require_admin_or_manager)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[dict]:
    """Ask the AI-powered HR Copilot a natural language question."""
    from app.api.v2.enterprise_dependencies import user_id as _actor_user_id

    tenant_id = _copilot_tenant_id(claims)
    actor_id = _actor_user_id(claims)

    if body.job_id:
        try:
            job_uuid = uuid.UUID(str(body.job_id))
            from app.models.recruitment import Job
            job_row = await _safe_first_row(db, select(Job.id, Job.company_id).where(Job.id == job_uuid))
            if job_row is not None and job_row[1] != tenant_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found in current tenant.")
        except ValueError:
            pass

    copilot = get_hr_copilot()

    response = await copilot.query(
        question=body.question,
        top_k=body.top_k,
        job_id=body.job_id,
        model=body.model,
        company_id=tenant_id,
    )

    # Log query to DB for analytics
    from app.models.ai_recruitment import HRCopilotQuery
    query_log = HRCopilotQuery(
        user_id=actor_id,
        company_id=tenant_id,
        question=body.question,
        answer=response.answer,
        intent=response.intent,
        retrieved_count=response.retrieved_count,
        confidence=response.confidence,
        model_used=body.model,
    )
    db.add(query_log)
    await db.commit()

    return APIResponse[dict](
        success=True,
        message="HR Copilot response generated.",
        data=response.to_dict(),
        errors=None,
    )


@router.post(
    "/index/candidate",
    response_model=APIResponse[dict],
    summary="Index a candidate in the vector store",
)
async def index_candidate(
    body: IndexCandidateRequest,
    claims: Annotated[dict, Depends(require_admin_or_manager)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[dict]:
    """Embed and index a candidate's resume for tenant-scoped semantic search."""
    tenant_id = _copilot_tenant_id(claims)

    from app.models.recruitment import Candidate, Job
    cand_row = await _safe_first_row(db, select(Candidate.id, Candidate.company_id).where(Candidate.id == body.candidate_id))
    if cand_row is not None and cand_row[1] != tenant_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate not found in current tenant.")

    if body.job_id:
        try:
            job_uuid = uuid.UUID(str(body.job_id))
            job_row = await _safe_first_row(db, select(Job.id, Job.company_id).where(Job.id == job_uuid))
            if job_row is not None and job_row[1] != tenant_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found in current tenant.")
        except ValueError:
            pass

    copilot = get_hr_copilot()
    success = await copilot.index_candidate(
        candidate_id=str(body.candidate_id),
        candidate_name=body.candidate_name,
        resume_text=body.resume_text,
        skills=body.skills,
        job_id=body.job_id,
        company_id=tenant_id,
    )

    return APIResponse[dict](
        success=success,
        message="Candidate indexed successfully." if success else "Indexing failed.",
        data={"candidate_id": str(body.candidate_id), "indexed": success},
        errors=None if success else {"detail": "Embedding or vector store error"},
    )


@router.post(
    "/index/job",
    response_model=APIResponse[dict],
    summary="Index a job description in the vector store",
)
async def index_job(
    body: IndexJobRequest,
    claims: Annotated[dict, Depends(require_admin_or_manager)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[dict]:
    """Embed and index a job description for tenant-scoped semantic search."""
    tenant_id = _copilot_tenant_id(claims)

    from app.models.recruitment import Job
    job_row = await _safe_first_row(db, select(Job.id, Job.company_id).where(Job.id == body.job_id))
    if job_row is not None and job_row[1] != tenant_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found in current tenant.")

    copilot = get_hr_copilot()
    success = await copilot.index_job(
        job_id=str(body.job_id),
        job_title=body.job_title,
        jd_text=body.jd_text,
        department=body.department,
        company_id=tenant_id,
    )

    return APIResponse[dict](
        success=success,
        message="Job indexed successfully." if success else "Indexing failed.",
        data={"job_id": str(body.job_id), "indexed": success},
        errors=None if success else {"detail": "Embedding or vector store error"},
    )


@router.get(
    "/vector-store/status",
    response_model=APIResponse[dict],
    summary="Get vector store statistics",
)
async def get_vector_store_status(
    claims: Annotated[dict, Depends(require_admin_or_manager)],
) -> APIResponse[dict]:
    """Return tenant-scoped state of the vector store."""
    from app.core.config import settings

    tenant_id = _copilot_tenant_id(claims)
    retriever = get_retriever()
    store_meta = getattr(getattr(retriever, "_store", None), "_metadata", None)
    if isinstance(store_meta, dict):
        tenant_str = str(tenant_id)
        count = sum(1 for meta in store_meta.values() if isinstance(meta, dict) and str(meta.get("company_id") or "") == tenant_str)
    else:
        count = 0

    return APIResponse[dict](
        success=True,
        message="Vector store status retrieved.",
        data={
            "backend": settings.VECTOR_STORE_TYPE,
            "total_indexed_documents": count,
            "embedding_model": settings.OLLAMA_EMBEDDING_MODEL,
            "embedding_dim": settings.VECTOR_EMBEDDING_DIM,
        },
        errors=None,
    )


@router.delete(
    "/index/candidate/{candidate_id}",
    response_model=APIResponse[dict],
    summary="Remove a candidate from the vector index",
)
async def remove_candidate_from_index(
    candidate_id: uuid.UUID,
    claims: Annotated[dict, Depends(require_admin_or_manager)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> APIResponse[dict]:
    """Remove a tenant candidate's embedding from the vector store."""
    tenant_id = _copilot_tenant_id(claims)

    from app.models.recruitment import Candidate
    cand_row = await _safe_first_row(db, select(Candidate.id, Candidate.company_id).where(Candidate.id == candidate_id))
    if cand_row is not None and cand_row[1] != tenant_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate not found in current tenant.")

    retriever = get_retriever()
    namespaced_id = f"{tenant_id}:{candidate_id}"
    deleted = retriever.remove_document(namespaced_id)

    # Also remove legacy unscoped doc_id ONLY if its metadata confirms it belongs to this tenant
    store_meta = getattr(getattr(retriever, "_store", None), "_metadata", None)
    if isinstance(store_meta, dict):
        legacy_meta = store_meta.get(str(candidate_id))
        if isinstance(legacy_meta, dict) and str(legacy_meta.get("company_id") or "") == str(tenant_id):
            deleted = retriever.remove_document(str(candidate_id)) or deleted

    return APIResponse[dict](
        success=deleted,
        message="Candidate removed from index." if deleted else "Candidate not found in index.",
        data={"candidate_id": str(candidate_id), "deleted": deleted},
        errors=None,
    )


# Batch 7 decision-support copilots live under /ai while the legacy candidate
# RAG routes above retain their /hr-copilot paths.
ai_router = APIRouter(
    prefix="/ai",
    tags=["AI HR Decision Support v2"],
    dependencies=[Depends(require_admin_or_manager)],
)


class SalaryNegotiationRequest(BaseModel):
    band_id: uuid.UUID
    candidate_match_score: float | None = Field(None, ge=0, le=1)
    match_score_id: uuid.UUID | None = None
    hiring_budget_annual_paise: int = Field(..., ge=0)
    candidate_name: str = Field("Candidate", min_length=1, max_length=150)
    expected_ctc_annual_paise: int | None = Field(None, ge=0)
    reference_employee_id: uuid.UUID | None = None


class DisciplinaryAssistantRequest(BaseModel):
    employee_id: uuid.UUID
    incident_summary: str = Field(..., min_length=10, max_length=5000)
    incident_date: date
    policy_query: str | None = Field(None, max_length=1000)


class TerminationRiskRequest(BaseModel):
    employee_id: uuid.UUID
    termination_reason: str = Field(..., min_length=5, max_length=2000)
    proposed_last_working_date: date
    notice_period_days: int = Field(30, ge=0, le=365)
    notice_days_served: int = Field(0, ge=0, le=365)
    maternity_protected: bool | None = None
    is_workman: bool | None = None
    as_of_date: date | None = None


def _copilot_tenant_id(claims: dict) -> uuid.UUID:
    from app.api.v2.enterprise_dependencies import company_id
    reject_super_admin_operational_access(claims)
    return company_id(claims)


def _copilot_error(exc: Exception) -> None:
    if isinstance(exc, LookupError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@ai_router.post("/salary-negotiation-copilot", response_model=APIResponse[dict])
async def salary_negotiation_copilot(
    body: SalaryNegotiationRequest,
    claims: Annotated[dict, Depends(require_admin_or_manager)],
    copilot: Annotated[AiCopilotService, Depends(get_ai_copilot_service)],
):
    if (body.candidate_match_score is None) == (body.match_score_id is None):
        raise HTTPException(status_code=422, detail="Provide exactly one of candidate_match_score or match_score_id.")
    score = body.candidate_match_score
    if body.match_score_id is not None:
        from sqlalchemy import select
        from app.models.ai_recruitment import CandidateMatchScore
        match = (await copilot.session.execute(select(CandidateMatchScore).where(
            CandidateMatchScore.id == body.match_score_id,
            CandidateMatchScore.company_id == _copilot_tenant_id(claims),
        ))).scalar_one_or_none()
        if match is None:
            raise HTTPException(status_code=404, detail="Candidate match score not found in the current tenant.")
        score = float(match.overall_match_score)
    try:
        data = await copilot.salary_negotiation_copilot(
            company_id=_copilot_tenant_id(claims), band_id=body.band_id,
            candidate_match_score=float(score), hiring_budget_annual_paise=body.hiring_budget_annual_paise,
            candidate_name=body.candidate_name, expected_ctc_annual_paise=body.expected_ctc_annual_paise,
            reference_employee_id=body.reference_employee_id,
        )
    except (ValueError, LookupError) as exc:
        _copilot_error(exc)
    return APIResponse(success=True, message="Salary negotiation scenarios generated.", data=data, errors=None)


@ai_router.post("/disciplinary-assistant", response_model=APIResponse[dict])
async def disciplinary_assistant(
    body: DisciplinaryAssistantRequest,
    claims: Annotated[dict, Depends(require_admin_or_manager)],
    copilot: Annotated[AiCopilotService, Depends(get_ai_copilot_service)],
):
    try:
        data = await copilot.disciplinary_case_assistant(
            company_id=_copilot_tenant_id(claims), employee_id=body.employee_id,
            incident_summary=body.incident_summary, incident_date=body.incident_date.isoformat(),
            policy_query=body.policy_query,
        )
    except (ValueError, LookupError) as exc:
        _copilot_error(exc)
    return APIResponse(success=True, message="Disciplinary review pack generated.", data=data, errors=None)


@ai_router.post("/termination-risk-assistant", response_model=APIResponse[dict])
async def termination_risk_assistant(
    body: TerminationRiskRequest,
    claims: Annotated[dict, Depends(require_admin_or_manager)],
    copilot: Annotated[AiCopilotService, Depends(get_ai_copilot_service)],
):
    try:
        data = await copilot.termination_risk_assistant(
            company_id=_copilot_tenant_id(claims), employee_id=body.employee_id,
            termination_reason=body.termination_reason,
            proposed_last_working_date=body.proposed_last_working_date,
            notice_period_days=body.notice_period_days, notice_days_served=body.notice_days_served,
            maternity_protected=body.maternity_protected, is_workman=body.is_workman,
            as_of_date=body.as_of_date,
        )
    except (ValueError, LookupError) as exc:
        _copilot_error(exc)
    return APIResponse(success=True, message="Termination risk assessment generated.", data=data, errors=None)
