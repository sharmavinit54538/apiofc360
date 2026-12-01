"""Schemas for AI Hub Leave Assistant module (/api/v1/ai-hub/leave-assistant/*)."""

from __future__ import annotations

from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field


class LeaveAssistantOverview(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    totalLeaves: int = 0
    pendingApprovals: int = 0
    conflictsDetected: int = 0
    averageLeaveDays: Optional[float] = None
    teamAvailabilityPct: Optional[float] = None
    peakLeaveRisk: str = "NO_DATA"
    hasData: bool = False


class AnalyzeLeaveRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    timeframe: str = "30d"
    department: Optional[str] = None


class LeaveAnalysisResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    timeframe: str
    department: Optional[str] = None
    totalRequests: int = 0
    approvalRate: Optional[float] = None
    avgDurationDays: Optional[float] = None
    peakMonths: list[str] = Field(default_factory=list)
    topLeaveTypes: list[dict[str, Any]] = Field(default_factory=list)
    conflictsCount: int = 0
    recommendations: list[str] = Field(default_factory=list)


class ForecastLeaveRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    startDate: str
    endDate: str
    department: Optional[str] = None


class LeaveForecastDataPoint(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    periodLabel: str
    expectedLeaveDays: float = 0.0
    riskLevel: str = "LOW"
    affectedDepartment: Optional[str] = None


class LeaveForecastResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    startDate: str
    endDate: str
    department: Optional[str] = None
    totalExpectedDays: float = 0.0
    projectedImpactLevel: str = "NO_DATA"
    forecast: list[LeaveForecastDataPoint] = Field(default_factory=list)
    coverageRecommendations: list[str] = Field(default_factory=list)
