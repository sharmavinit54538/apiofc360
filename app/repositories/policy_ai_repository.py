"""AI Policy Assistant Repository executing tenant-isolated RAG searches, document CRUD, and DB history queries."""

from __future__ import annotations

import logging
import math
import re
import uuid
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import and_, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.core_modules import AIInteraction
from app.models.policy import CompanyPolicyChunk, CompanyPolicyDocument

logger = logging.getLogger(__name__)

_STOP_WORDS = {
    "the", "is", "at", "which", "on", "for", "a", "an", "and", "or", "of",
    "to", "in", "with", "what", "when", "where", "who", "how", "why", "can",
    "do", "does", "are", "be", "am", "my", "our", "your", "i", "we", "you",
    "it", "this", "that", "from", "by", "as", "if", "me", "about", "tell",
    "please", "policy", "policies", "company", "hr",
}


def cosine_similarity(v1: list[float], v2: list[float]) -> float:
    """Compute cosine similarity between two equal-length vectors."""
    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0
    dot_product = sum(a * b for a, b in zip(v1, v2))
    norm_v1 = math.sqrt(sum(a * a for a in v1))
    norm_v2 = math.sqrt(sum(b * b for b in v2))
    if not norm_v1 or not norm_v2:
        return 0.0
    return dot_product / (norm_v1 * norm_v2)


def tokenize_terms(text: str) -> List[str]:
    """Extract normalized alphanumeric search terms removing common filler words."""
    tokens = re.findall(r"[a-z0-9]{2,}", (text or "").lower())
    return [t for t in tokens if t not in _STOP_WORDS]


def lexical_relevance(query_text: str, query_terms: List[str], chunk_text: str, doc_title: str, doc_category: str) -> float:
    """Compute bounded [0.0, 1.0] lexical relevance combining token overlap and phrase matches."""
    if not query_terms:
        return 0.0
    haystack = f"{doc_title} {doc_category} {chunk_text}".lower()
    haystack_tokens = set(re.findall(r"[a-z0-9]{2,}", haystack))
    matched = sum(1 for t in query_terms if t in haystack_tokens)
    base_overlap = matched / len(set(query_terms))
    # Exact contiguous multi-word phrase boost
    q_clean = " ".join(query_terms)
    phrase_bonus = 0.25 if len(query_terms) >= 2 and q_clean in haystack else 0.0
    return min(1.0, base_overlap + phrase_bonus)


class PolicyAIRepository:
    """Repository querying database models strictly scoped by company_id."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_company_documents(
        self,
        company_id: uuid.UUID,
        *,
        category: Optional[str] = None,
        status: Optional[str] = None,
        search: Optional[str] = None,
    ) -> List[CompanyPolicyDocument]:
        """Fetch policy documents strictly for one company."""
        if not company_id:
            return []
        stmt = (
            select(CompanyPolicyDocument)
            .where(CompanyPolicyDocument.company_id == company_id)
            .order_by(CompanyPolicyDocument.created_at.desc())
        )
        if category:
            stmt = stmt.where(func.upper(CompanyPolicyDocument.category) == category.strip().upper())
        if status:
            stmt = stmt.where(func.upper(CompanyPolicyDocument.status) == status.strip().upper())
        if search and search.strip():
            pat = f"%{search.strip()}%"
            stmt = stmt.where(
                CompanyPolicyDocument.title.ilike(pat)
                | CompanyPolicyDocument.raw_content.ilike(pat)
                | CompanyPolicyDocument.category.ilike(pat)
            )
        res = await self.session.execute(stmt)
        return list(res.scalars().all())

    async def get_chunk_counts(self, document_ids: Sequence[uuid.UUID]) -> Dict[uuid.UUID, int]:
        """Count indexed chunks per policy document ID without loading vector payloads."""
        if not document_ids:
            return {}
        stmt = (
            select(CompanyPolicyChunk.policy_document_id, func.count(CompanyPolicyChunk.id))
            .where(CompanyPolicyChunk.policy_document_id.in_(list(document_ids)))
            .group_by(CompanyPolicyChunk.policy_document_id)
        )
        rows = (await self.session.execute(stmt)).all()
        return {doc_id: int(cnt or 0) for doc_id, cnt in rows}

    async def get_document_by_id(
        self,
        document_id: uuid.UUID,
        *,
        company_id: uuid.UUID,
    ) -> Optional[CompanyPolicyDocument]:
        """Fetch single policy document strictly scoped by company_id."""
        if not company_id:
            return None
        stmt = select(CompanyPolicyDocument).where(
            and_(
                CompanyPolicyDocument.id == document_id,
                CompanyPolicyDocument.company_id == company_id,
            )
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def search_published_chunks(
        self,
        *,
        company_id: uuid.UUID,
        query_text: str,
        query_vector: Optional[List[float]] = None,
        allowed_document_ids: Optional[Sequence[uuid.UUID]] = None,
        category: Optional[str] = None,
        top_k: int = 5,
    ) -> List[Tuple[CompanyPolicyChunk, float]]:
        """Hybrid vector + lexical similarity search restricted to published, caller-authorized company policies."""
        if not company_id:
            return []
        if allowed_document_ids is not None and len(allowed_document_ids) == 0:
            return []

        stmt = (
            select(CompanyPolicyChunk)
            .join(CompanyPolicyChunk.document)
            .options(selectinload(CompanyPolicyChunk.document))
            .where(
                and_(
                    CompanyPolicyDocument.company_id == company_id,
                    func.upper(CompanyPolicyDocument.status) == "PUBLISHED",
                )
            )
            .order_by(CompanyPolicyDocument.created_at.desc(), CompanyPolicyChunk.chunk_order.asc())
        )
        if allowed_document_ids is not None:
            stmt = stmt.where(CompanyPolicyDocument.id.in_(list(allowed_document_ids)))
        if category:
            stmt = stmt.where(func.upper(CompanyPolicyDocument.category) == category.strip().upper())

        chunks = list((await self.session.execute(stmt)).scalars().all())
        if not chunks:
            return []

        query_terms = tokenize_terms(query_text)
        has_valid_qvec = bool(query_vector and len(query_vector) > 0)

        scored: List[Tuple[CompanyPolicyChunk, float]] = []
        for c in chunks:
            doc = c.document
            doc_title = doc.title if doc else ""
            doc_cat = doc.category if doc else ""

            lex = lexical_relevance(query_text, query_terms, c.chunk_text, doc_title, doc_cat)
            vec_sim = 0.0
            if has_valid_qvec and c.vector and len(c.vector) == len(query_vector or []):
                vec_sim = max(0.0, cosine_similarity(query_vector or [], c.vector))

            if vec_sim > 0.0 and lex > 0.0:
                score = 0.6 * vec_sim + 0.4 * lex
            elif vec_sim > 0.0:
                score = vec_sim
            else:
                score = lex

            # Filter out weakly matching chunks so AI returns honest no-answer when topic isn't covered
            if lex >= 0.34 or vec_sim >= 0.62 or not query_terms:
                scored.append((c, round(float(score), 3)))

        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:top_k]

    async def create_policy_interaction(
        self,
        *,
        company_id: uuid.UUID,
        user_id: uuid.UUID,
        question: str,
        answer: str,
        model_name: str,
        tokens_used: int,
        conversation_id: str,
        sources: List[Dict[str, Any]],
        confidence: Optional[float],
        grounded: bool,
    ) -> AIInteraction:
        """Persist Policy Assistant Q&A exchange to PostgreSQL ai_interactions."""
        row = AIInteraction(
            id=uuid.uuid4(),
            company_id=company_id,
            user_id=user_id,
            module="policy_assistant",
            prompt=question,
            response=answer,
            model_name=model_name,
            tokens_used=tokens_used,
            metadata_json={
                "conversation_id": conversation_id,
                "sources": sources,
                "confidence": confidence,
                "grounded": grounded,
            },
        )
        self.session.add(row)
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def get_chat_history(
        self,
        *,
        company_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: Optional[str] = None,
        limit: int = 50,
    ) -> List[AIInteraction]:
        """Fetch caller's persisted Policy Assistant history strictly within tenant."""
        stmt = (
            select(AIInteraction)
            .where(
                and_(
                    AIInteraction.company_id == company_id,
                    AIInteraction.user_id == user_id,
                    AIInteraction.module == "policy_assistant",
                )
            )
            .order_by(AIInteraction.created_at.asc())
            .limit(limit)
        )
        rows = list((await self.session.execute(stmt)).scalars().all())
        if conversation_id:
            rows = [
                r for r in rows
                if isinstance(r.metadata_json, dict)
                and str(r.metadata_json.get("conversation_id") or "") == conversation_id
            ]
        return rows

    async def get_recent_company_topics(
        self,
        *,
        company_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        limit: int = 5,
    ) -> Tuple[int, List[str], Optional[str]]:
        """Count persisted queries and extract top/recent topics for tenant (or user) without fabrication."""
        filters = [
            AIInteraction.company_id == company_id,
            AIInteraction.module == "policy_assistant",
        ]
        if user_id is not None:
            filters.append(AIInteraction.user_id == user_id)

        total_count = int(
            (
                await self.session.execute(
                    select(func.count(AIInteraction.id)).where(and_(*filters))
                )
            ).scalar()
            or 0
        )

        recent_rows = (
            await self.session.execute(
                select(AIInteraction.prompt, AIInteraction.created_at)
                .where(and_(*filters))
                .order_by(AIInteraction.created_at.desc())
                .limit(25)
            )
        ).all()

        last_ts = recent_rows[0][1].isoformat() if recent_rows and recent_rows[0][1] else None
        freq = Counter(str(p).strip() for p, _ in recent_rows if p and str(p).strip())
        topics = [prompt for prompt, _ in freq.most_common(limit)]
        return total_count, topics, last_ts

    async def delete_conversation(
        self,
        *,
        company_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: str,
    ) -> int:
        """Delete caller's persisted Policy Assistant rows matching conversation_id."""
        rows = await self.get_chat_history(
            company_id=company_id,
            user_id=user_id,
            conversation_id=conversation_id,
            limit=200,
        )
        if not rows:
            return 0
        ids = [r.id for r in rows]
        await self.session.execute(
            delete(AIInteraction).where(
                and_(
                    AIInteraction.id.in_(ids),
                    AIInteraction.company_id == company_id,
                    AIInteraction.user_id == user_id,
                )
            )
        )
        await self.session.commit()
        return len(ids)

    async def save_feedback(
        self,
        *,
        company_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: str,
        rating: int,
        feedback_text: Optional[str] = None,
    ) -> bool:
        """Attach rating metadata to the latest matching interaction for caller & tenant."""
        rows = await self.get_chat_history(
            company_id=company_id,
            user_id=user_id,
            conversation_id=conversation_id,
            limit=50,
        )
        if not rows:
            return False
        target = rows[-1]
        meta = dict(target.metadata_json or {})
        meta["rating"] = rating
        if feedback_text:
            meta["feedback_text"] = feedback_text.strip()
        target.metadata_json = meta
        await self.session.commit()
        return True
