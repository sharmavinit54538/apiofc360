"""Pydantic schemas for Settings Core Module."""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional
from uuid import UUID
from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class CompanyConfigSectionUpdate(BaseModel):
    # inferred field — confirm with product/spec owner
    config: Dict[str, Any] = Field(default_factory=dict, description="Key-value dictionary for settings section")


class EmploymentTypeCreateRequest(BaseModel):
    # inferred field — confirm with product/spec owner
    name: str = Field(..., description="Full-Time, Contract, Intern, Part-Time")
    # inferred field — confirm with product/spec owner
    code: str = Field(..., description="Short code like FT, CT, INT")
    # inferred field — confirm with product/spec owner
    description: Optional[str] = None
    # inferred field — confirm with product/spec owner
    is_active: bool = True


class DesignationCreateRequest(BaseModel):
    # inferred field — confirm with product/spec owner
    name: str = Field(..., description="Job designation title e.g. Senior Software Engineer")
    # inferred field — confirm with product/spec owner
    description: Optional[str] = None


class HolidayCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    name: str = Field(
        ...,
        min_length=1,
        max_length=150,
        validation_alias=AliasChoices("name", "holiday_name", "title"),
        description="Holiday title e.g. Diwali, Independence Day",
    )
    holiday_date: date = Field(..., validation_alias=AliasChoices("holiday_date", "date"))
    type: str = Field(
        "national",
        validation_alias=AliasChoices("type", "holiday_type"),
        description="NATIONAL | REGIONAL | COMPANY_HOLIDAY | OPTIONAL | RESTRICTED",
    )
    branch_id: Optional[UUID] = None
    branch: Optional[str] = Field(None, max_length=100)
    country: Optional[str] = Field(None, max_length=100)
    state: Optional[str] = Field(None, max_length=100)
    department: Optional[str] = Field(None, max_length=100)
    is_recurring: bool = Field(False, description="Whether this recurs annually")
    is_optional: Optional[bool] = None
    description: Optional[str] = Field(None, max_length=1000)


class MasterItemResponse(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    created_at: Optional[str] = None
    # inferred field — confirm with product/spec owner
    extra: Dict[str, Any] = Field(default_factory=dict)

    class Config:
        from_attributes = True
