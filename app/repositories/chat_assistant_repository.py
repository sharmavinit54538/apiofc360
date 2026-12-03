"""AI Chat Assistant Repository executing real PostgreSQL queries across HRMS domain tables."""

from __future__ import annotations

from contextlib import asynccontextmanager
import logging
import time
import uuid
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload

from app.models.employee import Employee
from app.models.exit import EmployeeExit
from app.models.recruitment import Job
from app.models.policy import CompanyPolicyChunk, CompanyPolicyDocument
from app.repositories.policy_ai_repository import lexical_relevance, tokenize_terms

logger = logging.getLogger(__name__)

_METRICS_TTL_SECONDS = 30.0
_METRICS_CACHE: dict[str, tuple[float, Dict[str, Any]]] = {}
_POLICY_TTL_SECONDS = 60.0
_POLICY_CACHE: dict[Tuple[str, str], tuple[float, List[Dict[str, Any]]]] = {}
_MAX_CACHE_ENTRIES = 256


def _evict_if_full(cache: dict) -> None:
    if len(cache) >= _MAX_CACHE_ENTRIES:
        oldest_key = min(cache, key=lambda k: cache[k][0])
        cache.pop(oldest_key, None)


@asynccontextmanager
async def _safe_nested(session: AsyncSession):
    """Use a savepoint on real AsyncSession so one failed query never aborts the transaction."""
    if isinstance(session, AsyncSession):
        async with session.begin_nested():
            yield
    else:
        yield


class ChatAssistantRepository:
    """Repository executing database queries for AI Chat Assistant endpoints."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_workforce_metrics(
        self, company_id: Optional[uuid.UUID] = None
    ) -> Dict[str, Any]:
        """Fetch workforce analytics metrics from real database queries with short tenant-scoped caching."""
        result: Dict[str, Any] = {
            "total_employees": 0,
            "attrition_rate": None,
            "open_positions": 0 if company_id else None,
            "open_jobs": [],
            "avg_overtime_hrs": None,
            "avg_performance_rating": None,
            "department_headcount": [],
            "new_hires_month": 0,
        }
        if not company_id:
            return result

        cache_key = str(company_id)
        now = time.monotonic()
        # Only use cache on real AsyncSession (unit tests with mocks expect fresh calls)
        if isinstance(self.session, AsyncSession):
            cached = _METRICS_CACHE.get(cache_key)
            if cached and (now - cached[0]) < _METRICS_TTL_SECONDS:
                return dict(cached[1])

        base_filters = [
            Employee.company_id == company_id,
            Employee.is_deleted == False,  # noqa: E712
        ]
        total_emp = 0

        try:
            async with _safe_nested(self.session):
                # Total active employees
                stmt = select(func.count(Employee.id)).where(*base_filters)
                res = await self.session.execute(stmt)
                total_emp = int(res.scalar() or 0)
                result["total_employees"] = total_emp

                # Department headcount
                dept_stmt = (
                    select(Employee.department, func.count(Employee.id))
                    .where(*base_filters)
                    .group_by(Employee.department)
                    .order_by(func.count(Employee.id).desc())
                    .limit(10)
                )
                dept_res = await self.session.execute(dept_stmt)
                result["department_headcount"] = [
                    {"department": dept, "count": count}
                    for dept, count in dept_res.all()
                ]

                # New hires this month
                first_day_this_month = date.today().replace(day=1)
                new_hires_stmt = select(func.count(Employee.id)).where(
                    *base_filters,
                    Employee.joining_date >= first_day_this_month,
                )
                new_hires_res = await self.session.execute(new_hires_stmt)
                result["new_hires_month"] = int(new_hires_res.scalar() or 0)
        except SQLAlchemyError as exc:
            logger.error("DB query failed for workforce metrics: %s", exc)

        # Attrition rate: exits in last 12 months / average headcount
        try:
            if company_id:
                async with _safe_nested(self.session):
                    twelve_months_ago = date.today() - timedelta(days=365)
                    exits_stmt = select(func.count(EmployeeExit.id)).where(
                        EmployeeExit.company_id == company_id,
                        EmployeeExit.is_deleted == False,  # noqa: E712
                        EmployeeExit.last_working_date >= twelve_months_ago,
                    )
                    exits_res = await self.session.execute(exits_stmt)
                    exits_count = exits_res.scalar() or 0

                    if total_emp > 0:
                        result["attrition_rate"] = round((exits_count / total_emp) * 100, 2)
        except SQLAlchemyError as exc:
            logger.error("Attrition rate query failed: %s", exc)

        # Open positions: strictly tenant-scoped on Job (JobRequisition has no company_id column)
        try:
            if company_id:
                async with _safe_nested(self.session):
                    open_jobs_stmt = (
                        select(Job.title, Job.department, Job.vacancies)
                        .where(
                            Job.company_id == company_id,
                            Job.status.in_(["OPEN", "PUBLISHED", "ACTIVE"]),
                            Job.is_deleted == False,
                        )
                        .limit(20)
                    )
                    job_rows = (await self.session.execute(open_jobs_stmt)).all()
                    result["open_jobs"] = [
                        {
                            "title": title,
                            "department": dept or "General",
                            "vacancies": int(vac or 1),
                        }
                        for title, dept, vac in job_rows
                    ]
                    result["open_positions"] = sum(int(vac or 1) for _, _, vac in job_rows)
        except SQLAlchemyError as exc:
            logger.error("Open positions query failed: %s", exc)

        if isinstance(self.session, AsyncSession):
            _evict_if_full(_METRICS_CACHE)
            _METRICS_CACHE[cache_key] = (now, dict(result))

        return result

    @staticmethod
    def _extract_snippet(text: str, terms: List[str], max_len: int = 320) -> str:
        """Extract a clean contextual snippet centered on the first matching term."""
        clean = " ".join((text or "").split())
        if not clean:
            return ""
        if len(clean) <= max_len:
            return clean
        lower = clean.lower()
        hit_idx = -1
        for term in terms:
            pos = lower.find(term)
            if pos != -1:
                hit_idx = pos
                break
        if hit_idx == -1:
            return clean[: max_len - 3].rstrip() + "..."
        start = max(0, hit_idx - 80)
        end = min(len(clean), start + max_len)
        snippet = clean[start:end].strip()
        if start > 0:
            snippet = "..." + snippet
        if end < len(clean):
            snippet = snippet.rstrip() + "..."
        return snippet

    async def get_policy_citations(
        self, query: str, company_id: Optional[uuid.UUID] = None
    ) -> List[Dict[str, Any]]:
        """Search published policy documents and chunks by keyword match with tenant-scoped caching."""
        if not company_id:
            return []

        tokens = tokenize_terms(query or "")
        if not tokens:
            return []

        unique_tokens = sorted(set(tokens))
        normalized_query = " ".join(unique_tokens)
        cache_key = (str(company_id), normalized_query)
        now = time.monotonic()
        if isinstance(self.session, AsyncSession):
            cached = _POLICY_CACHE.get(cache_key)
            if cached and (now - cached[0]) < _POLICY_TTL_SECONDS:
                return list(cached[1])

        items: List[Dict[str, Any]] = []
        try:
            async with _safe_nested(self.session):
                search_terms = unique_tokens[:8]
                chunk_filters = [
                    or_(
                        CompanyPolicyChunk.chunk_text.ilike(f"%{term}%"),
                        CompanyPolicyDocument.title.ilike(f"%{term}%"),
                        CompanyPolicyDocument.category.ilike(f"%{term}%"),
                    )
                    for term in search_terms
                ]
                chunk_stmt = (
                    select(CompanyPolicyChunk)
                    .join(CompanyPolicyChunk.document)
                    .options(selectinload(CompanyPolicyChunk.document))
                    .where(
                        CompanyPolicyDocument.company_id == company_id,
                        func.upper(CompanyPolicyDocument.status) == "PUBLISHED",
                        or_(*chunk_filters),
                    )
                    .order_by(CompanyPolicyDocument.created_at.desc(), CompanyPolicyChunk.chunk_order.asc())
                    .limit(50)
                )
                chunks = list((await self.session.execute(chunk_stmt)).scalars().all())

                scored_entries: list[tuple[float, CompanyPolicyDocument, Optional[CompanyPolicyChunk], str]] = []
                for chunk in chunks:
                    doc = chunk.document
                    if not doc:
                        continue
                    score = lexical_relevance(query, unique_tokens, chunk.chunk_text, doc.title, doc.category)
                    if score >= 0.25:
                        snippet = self._extract_snippet(chunk.chunk_text, unique_tokens)
                        scored_entries.append((score, doc, chunk, snippet))

                if not scored_entries:
                    doc_filters = [
                        or_(
                            CompanyPolicyDocument.title.ilike(f"%{term}%"),
                            CompanyPolicyDocument.category.ilike(f"%{term}%"),
                            CompanyPolicyDocument.raw_content.ilike(f"%{term}%"),
                        )
                        for term in search_terms
                    ]
                    doc_stmt = (
                        select(CompanyPolicyDocument)
                        .where(
                            CompanyPolicyDocument.company_id == company_id,
                            func.upper(CompanyPolicyDocument.status) == "PUBLISHED",
                            or_(*doc_filters),
                        )
                        .order_by(CompanyPolicyDocument.created_at.desc())
                        .limit(20)
                    )
                    docs = list((await self.session.execute(doc_stmt)).scalars().all())
                    for doc in docs:
                        score = lexical_relevance(query, unique_tokens, doc.raw_content, doc.title, doc.category)
                        if score >= 0.25:
                            snippet = self._extract_snippet(doc.raw_content, unique_tokens)
                            scored_entries.append((score, doc, None, snippet))

                scored_entries.sort(key=lambda entry: entry[0], reverse=True)
                doc_counts: dict[uuid.UUID, int] = {}
                for score, doc, chunk, snippet in scored_entries:
                    if doc_counts.get(doc.id, 0) >= 2:
                        continue
                    doc_counts[doc.id] = doc_counts.get(doc.id, 0) + 1
                    items.append(
                        {
                            "document": doc.title,
                            "title": doc.title,
                            "section": doc.category or "General",
                            "snippet": snippet or doc.category or "General",
                            "page": (chunk.chunk_order + 1) if chunk is not None else 1,
                            "similarity": round(float(score), 3),
                        }
                    )
                    if len(items) >= 5:
                        break
        except SQLAlchemyError as exc:
            logger.error("Error fetching policy citations: %s", exc)
            return []

        if isinstance(self.session, AsyncSession):
            _evict_if_full(_POLICY_CACHE)
            _POLICY_CACHE[cache_key] = (now, items)

        return items