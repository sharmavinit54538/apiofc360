"""Pydantic schemas for public contact, customer feedback, testimonials, and Super Admin moderation."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


def _trim_text(value: Any) -> Any:
    """Trim string whitespace and convert empty strings to None."""
    if value is None:
        return None
    if isinstance(value, str):
        trimmed = value.strip()
        return trimmed if trimmed else None
    return value


class ContactCreateRequest(BaseModel):
    """Public contact inquiry submission payload."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(..., min_length=1, max_length=100)
    email: EmailStr = Field(..., max_length=255)
    company: str | None = Field(default=None, max_length=150)
    team_size: str | None = Field(default=None, max_length=50)
    message: str = Field(..., min_length=1, max_length=2000)
    website_url: str | None = Field(default=None)

    @field_validator("name", "message", mode="before")
    @classmethod
    def _clean_required_text(cls, value: Any, info) -> str:
        cleaned = _trim_text(value)
        if cleaned is None:
            raise ValueError(f"{info.field_name} is required.")
        if not isinstance(cleaned, str):
            raise ValueError(f"{info.field_name} must be a valid string.")
        return cleaned

    @field_validator("email", mode="before")
    @classmethod
    def _clean_email(cls, value: Any) -> str:
        cleaned = _trim_text(value)
        if cleaned is None:
            raise ValueError("email is required.")
        if not isinstance(cleaned, str):
            raise ValueError("email must be a valid string.")
        return cleaned.lower()

    @field_validator("company", "team_size", "website_url", mode="before")
    @classmethod
    def _clean_optional_text(cls, value: Any, info) -> str | None:
        cleaned = _trim_text(value)
        if cleaned is None:
            return None
        if not isinstance(cleaned, str):
            raise ValueError(f"{info.field_name} must be a valid string.")
        return cleaned


class FeedbackCreateRequest(BaseModel):
    """Public customer feedback submission payload."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(..., min_length=1, max_length=100)
    email: EmailStr = Field(..., max_length=255)
    company: str | None = Field(default=None, max_length=150)
    rating: int = Field(..., ge=1, le=5)
    message: str = Field(..., min_length=10, max_length=1000)
    publish_consent: bool = Field(default=False)
    source: str = Field(default="website")
    website_url: str | None = Field(default=None)

    @field_validator("name", "message", mode="before")
    @classmethod
    def _clean_required_text(cls, value: Any, info) -> str:
        cleaned = _trim_text(value)
        if cleaned is None:
            raise ValueError(f"{info.field_name} is required.")
        if not isinstance(cleaned, str):
            raise ValueError(f"{info.field_name} must be a valid string.")
        return cleaned

    @field_validator("email", mode="before")
    @classmethod
    def _clean_email(cls, value: Any) -> str:
        cleaned = _trim_text(value)
        if cleaned is None:
            raise ValueError("email is required.")
        if not isinstance(cleaned, str):
            raise ValueError("email must be a valid string.")
        return cleaned.lower()

    @field_validator("company", "website_url", mode="before")
    @classmethod
    def _clean_optional_text(cls, value: Any, info) -> str | None:
        cleaned = _trim_text(value)
        if cleaned is None:
            return None
        if not isinstance(cleaned, str):
            raise ValueError(f"{info.field_name} must be a valid string.")
        return cleaned

    @field_validator("rating", mode="before")
    @classmethod
    def _validate_rating(cls, value: Any) -> int:
        if isinstance(value, bool) or isinstance(value, float):
            raise ValueError("rating must be an integer between 1 and 5.")
        return value

    @field_validator("source", mode="before")
    @classmethod
    def _validate_source(cls, value: Any) -> str:
        cleaned = _trim_text(value)
        if cleaned != "website":
            raise ValueError("source must be 'website'.")
        return cleaned


class PublicSubmissionResponse(BaseModel):
    """Response for public contact and feedback POST submissions."""

    success: bool = True
    id: str | None = None


class PublicTestimonialItem(BaseModel):
    """Public testimonial record (no email or internal moderation fields)."""

    id: str
    name: str
    company: str | None = None
    rating: int
    message: str


class PublicTestimonialsResponse(BaseModel):
    """Public testimonials listing envelope."""

    items: list[PublicTestimonialItem]


class FeedbackModerationRequest(BaseModel):
    """Super Admin feedback status moderation payload."""

    model_config = ConfigDict(extra="ignore")

    status: Literal["approved", "rejected"]

    @field_validator("status", mode="before")
    @classmethod
    def _clean_status(cls, value: Any) -> Any:
        return _trim_text(value)


class AdminFeedbackItem(BaseModel):
    """Feedback item returned to Super Admin."""

    id: str
    name: str
    email: str
    company: str | None = None
    rating: int
    message: str
    publish_consent: bool
    status: str
    created_at: str


class AdminFeedbackModerationResponse(AdminFeedbackItem):
    """Updated feedback item returned after Super Admin approval/rejection."""

    reviewed_at: str | None = None
    reviewed_by: str | None = None


class AdminFeedbackListResponse(BaseModel):
    """Paginated Super Admin feedback list."""

    items: list[AdminFeedbackItem]
    total: int
    page: int
    limit: int


class AdminLeadItem(BaseModel):
    """Contact lead item returned to Super Admin."""

    id: str
    company_name: str | None = None
    contact_email: str
    name: str
    team_size: str | None = None
    message: str
    status: str
    created_at: str


class AdminLeadListResponse(BaseModel):
    """Super Admin contact leads list."""

    leads: list[AdminLeadItem]
