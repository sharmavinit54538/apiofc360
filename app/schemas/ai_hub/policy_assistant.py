"""Schemas for AI Hub Policy Assistant module (/api/v1/ai-hub/policy-assistant/*)."""

from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field


class PolicyAssistantOverview(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    totalPoliciesIndexed: int = 0
    publishedPoliciesCount: int = 0
    draftPoliciesCount: int = 0
    totalPolicyChunks: int = 0
    recentQueriesCount: int = 0
    coverageCategories: list[str] = Field(default_factory=list)
    categoryCounts: list[dict[str, Any]] = Field(default_factory=list)
    topQueriedTopics: list[str] = Field(default_factory=list)
    hasData: bool = False
    canManagePolicies: bool = False
    aiProviderAvailable: bool = False
    lastUpdated: Optional[str] = None
    summary: dict[str, Any] = Field(default_factory=dict)
    recentQueries: list[dict[str, Any]] = Field(default_factory=list)
    recentActivity: list[dict[str, Any]] = Field(default_factory=list)
    documents: list[dict[str, Any]] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)


class AskPolicyRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    question: str = Field(..., min_length=2, max_length=2000)
    conversation_id: Optional[str] = None
    department: Optional[str] = None
    jurisdiction: Optional[str] = None
    category: Optional[str] = None


class PolicyCitation(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    documentTitle: str
    documentId: Optional[str] = None
    section: Optional[str] = None
    page: Optional[int] = None
    similarity: float = 0.0


class AskPolicyResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    question: str
    answer: str
    grounded: bool = True
    confidence: Optional[float] = None
    conversationId: Optional[str] = None
    department: Optional[str] = None
    jurisdiction: Optional[str] = None
    citations: list[PolicyCitation] = Field(default_factory=list)
    followUpSuggestions: list[str] = Field(default_factory=list)


class CheckPolicyComplianceRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    documentText: Optional[str] = Field(None, min_length=10)
    documentUrl: Optional[str] = None
    policyId: Optional[str] = None
    standard: Optional[str] = None


class PolicyComplianceFinding(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    clause: str
    status: str  # COMPLIANT, NON_COMPLIANT, PARTIAL
    finding: str
    recommendation: Optional[str] = None


class CheckPolicyComplianceResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    overallStatus: str  # COMPLIANT, WARNING, NON_COMPLIANT, NO_DATA
    complianceScore: Optional[float] = None
    standardOrPolicy: str
    findingsCount: int = 0
    findings: list[PolicyComplianceFinding] = Field(default_factory=list)
    summary: str
