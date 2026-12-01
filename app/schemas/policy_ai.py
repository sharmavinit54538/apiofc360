"""Pydantic schemas for AI Policy Assistant module APIs."""

import uuid
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field


class SourceItem(BaseModel):
    """Citation source reference for AI policy answers."""

    document: str = Field(..., description="Document title e.g. Employee Handbook.pdf")
    document_id: Optional[str] = Field(None, description="UUID of cited policy document")
    section: str = Field("Policy Clause", description="Policy section heading or chunk")
    page: int = Field(1, description="Page or section number")
    similarity: float = Field(0.0, description="Relevance similarity score (0.0 to 1.0)")

    model_config = ConfigDict(from_attributes=True)


class PolicyChatRequest(BaseModel):
    """Request payload to ask the AI Policy Assistant a question."""

    query: str = Field(..., min_length=2, max_length=2000, description="User question")
    conversation_id: Optional[str] = Field(None, description="Optional conversation UUID string")
    language: Optional[str] = Field("English", description="Response language")
    company_id: Optional[uuid.UUID] = Field(None, description="Ignored for tenant override security")
    department_id: Optional[uuid.UUID] = Field(None, description="Optional department context UUID")
    category: Optional[str] = Field(None, description="Optional category filter")
    role: Optional[str] = Field(None, description="Optional role filter")


class PolicyChatResponse(BaseModel):
    """RAG Policy Assistant Chat response supporting dual camelCase and snake_case."""

    answer: str = Field(..., description="Grounded AI policy answer with citations or no-answer notice")
    grounded: bool = Field(True, description="True when answer was grounded in uploaded company policy documents")
    confidence: Optional[float] = Field(None, ge=0.0, le=1.0, description="Top citation relevance score or null")
    sources: list[SourceItem] = Field(default_factory=list, description="Citation sources")
    model: Optional[str] = Field(None, description="Configured LLM model name used")
    tokens_used: int = Field(0, description="Estimated tokens used")

    # camelCase properties
    conversationId: str = Field(..., description="Unique conversation session ID")
    followUpQuestions: list[str] = Field(default_factory=list, description="Grounded follow-up suggestions")
    relatedPolicies: list[str] = Field(default_factory=list, description="Related company policy titles")

    # snake_case properties
    conversation_id: str = Field(..., description="Unique conversation session ID")
    follow_up_questions: list[str] = Field(default_factory=list, description="Suggested follow-up questions")
    related_policies: list[str] = Field(default_factory=list, description="Related HR policy manuals")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PolicySearchRequest(BaseModel):
    """Payload to search company HR policies."""

    query: str = Field(..., min_length=2, max_length=500, description="Search query string")
    document_type: Optional[str] = Field(None, description="LEAVE | TRAVEL | IT | SECURITY | PAYROLL | COMPLIANCE | GENERAL")
    category: Optional[str] = Field(None, description="Category filter")
    top_k: int = Field(5, ge=1, le=20, description="Top K matches to return")


class PolicySearchMatchItem(BaseModel):
    """Match item in semantic/lexical policy search."""

    document_id: uuid.UUID
    document_title: str
    category: str
    section: str
    content_chunk: str
    similarity_score: float

    model_config = ConfigDict(from_attributes=True)


class PolicySearchResponse(BaseModel):
    """Response payload for HR Policy Search."""

    query: str
    total_matches: int
    matches: list[PolicySearchMatchItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class PolicySuggestionsResponse(BaseModel):
    """Suggested policy questions derived dynamically from company policy documents and history."""

    frequently_asked: list[str] = Field(default_factory=list)
    popular: list[str] = Field(default_factory=list)
    recently_asked: list[str] = Field(default_factory=list)
    role_based: list[str] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class PolicyHistoryItem(BaseModel):
    """Single question-answer record in conversation history persisted in PostgreSQL."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    conversation_id: str
    question: str
    answer: str
    timestamp: datetime
    confidence: Optional[float] = None
    sources: list[SourceItem] = Field(default_factory=list)
    model_name: Optional[str] = None
    tokens_used: int = 0

    model_config = ConfigDict(from_attributes=True)


class PolicyHistoryResponse(BaseModel):
    """List of past policy chat conversations."""

    total_conversations: int = 0
    history: list[PolicyHistoryItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class PolicyDocumentItem(BaseModel):
    """Summary of company policy document stored in PostgreSQL."""

    document_id: uuid.UUID
    title: str
    category: str
    snippet: str
    created_at: datetime
    updated_at: Optional[datetime] = None
    chunks_count: int = 0
    status: str = "PUBLISHED"
    processing_status: str = "INDEXED"
    version_number: str = "1.0"
    effective_date: Optional[str] = None
    has_file: bool = False
    file_name: Optional[str] = None
    target_departments: list[str] = Field(default_factory=list)
    target_roles: list[str] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class PolicyDocumentDetailResponse(PolicyDocumentItem):
    """Detailed preview payload for a company policy document."""

    raw_content: str = ""


class PolicyDocumentTextCreate(BaseModel):
    """JSON payload to create & index a company policy document from text."""

    title: str = Field(..., min_length=2, max_length=150)
    category: str = Field("GENERAL", min_length=2, max_length=50)
    raw_content: str = Field(..., min_length=10)
    version_number: str = Field("1.0", min_length=1, max_length=20)
    publish: bool = True
    target_departments: list[str] = Field(default_factory=list)
    target_roles: list[str] = Field(default_factory=list)


class PolicyDocumentsResponse(BaseModel):
    """List of available company policy documents."""

    total_documents: int = 0
    published_count: int = 0
    draft_count: int = 0
    total_chunks: int = 0
    documents: list[PolicyDocumentItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class PolicyFeedbackRequest(BaseModel):
    """Payload to rate or provide feedback on AI policy answers."""

    conversation_id: str = Field(..., min_length=1, max_length=120)
    rating: int = Field(..., ge=1, le=5, description="Star rating 1 to 5")
    feedback_text: Optional[str] = Field(None, max_length=1000, description="Optional feedback comments")


class PolicyFeedbackResponse(BaseModel):
    """Feedback submission acknowledgment."""

    message: str = "Thank you for your feedback!"
    conversation_id: str
    rating: int

    model_config = ConfigDict(from_attributes=True)
