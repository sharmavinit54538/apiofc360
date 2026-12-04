"""Pydantic schemas for internal communications, hardened announcements, categories, attachments, and analytics."""

from __future__ import annotations

from datetime import date, datetime, time
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.utils.html_sanitizer import html_to_plain_text, is_blank_rich_text

VALID_ANNOUNCEMENT_PRIORITIES: frozenset[str] = frozenset({"LOW", "MEDIUM", "HIGH", "URGENT"})
VALID_ANNOUNCEMENT_STATUSES: frozenset[str] = frozenset(
    {"DRAFT", "SCHEDULED", "PUBLISHED", "EXPIRED", "ARCHIVED"}
)
VALID_VISIBILITY_SCOPES: frozenset[str] = frozenset(
    {
        "ALL_EMPLOYEES",
        "DEPARTMENT",
        "BRANCH",
        "LOCATION",
        "DESIGNATION",
        "ROLE",
        "TEAM",
        "CUSTOM",
        "MULTI",
    }
)


def _trim_optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    trimmed = value.strip()
    return trimmed if trimmed else None


def _trim_str_list(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in values:
        val = str(item or "").strip()
        if val and val not in seen:
            seen.add(val)
            cleaned.append(val)
    return cleaned


class AnnouncementPublisherInfo(BaseModel):
    id: uuid.UUID | None = None
    name: str
    designation: str | None = None
    profile_photo_url: str | None = None


class AnnouncementAttachmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    announcement_id: uuid.UUID
    original_filename: str
    mime_type: str
    file_size: int
    scan_status: str = "CLEAN"
    download_url: str | None = None
    uploaded_by: uuid.UUID | None = None
    created_at: datetime


class AnnouncementCategoryCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)
    description: str | None = Field(default=None, max_length=255)
    color: str | None = Field(default=None, max_length=30)
    sort_order: int = Field(default=0, ge=0, le=1000)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        trimmed = (v or "").strip()
        if not trimmed or len(trimmed) < 2:
            raise ValueError("Category name must be at least 2 characters.")
        return trimmed

    @field_validator("description", "color", mode="before")
    @classmethod
    def trim_optionals(cls, v: str | None) -> str | None:
        return _trim_optional_str(v)


class AnnouncementCategoryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=80)
    description: str | None = Field(default=None, max_length=255)
    color: str | None = Field(default=None, max_length=30)
    is_active: bool | None = None
    sort_order: int | None = Field(default=None, ge=0, le=1000)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        trimmed = v.strip()
        if len(trimmed) < 2:
            raise ValueError("Category name must be at least 2 characters.")
        return trimmed

    @field_validator("description", "color", mode="before")
    @classmethod
    def trim_optionals(cls, v: str | None) -> str | None:
        return _trim_optional_str(v)


class AnnouncementCategoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    name: str
    slug: str
    description: str | None = None
    color: str | None = None
    is_system: bool = False
    is_active: bool = True
    sort_order: int = 0
    created_at: datetime
    updated_at: datetime


class AnnouncementCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    description: str = Field(..., min_length=1, max_length=100000)
    summary: str | None = Field(default=None, max_length=500)
    category: str = Field(default="General", min_length=1, max_length=80)
    category_id: uuid.UUID | None = None
    priority: str = Field(default="MEDIUM", max_length=20)
    department: str | None = Field(default=None, max_length=120)
    branch: str | None = Field(default=None, max_length=120)
    visibility: str = Field(default="ALL_EMPLOYEES", max_length=50)
    target_role: str | None = Field(default=None, max_length=100)
    target_designation: str | None = Field(default=None, max_length=120)
    target_employee_ids: list[uuid.UUID] | None = None
    target_departments: list[str] | None = None
    target_branches: list[str] | None = None
    target_designations: list[str] | None = None
    target_roles: list[str] | None = None
    target_teams: list[str] | None = None
    target_locations: list[str] | None = None
    audience_groups: dict[str, Any] | list[dict[str, Any]] | None = None
    publish_date: date | None = None
    publish_at: datetime | None = None
    expiry_date: date | None = None
    expires_at: datetime | None = None
    is_pinned: bool = False
    status: str = Field(default="DRAFT", max_length=30)
    require_acknowledgment: bool = False
    send_in_app_notification: bool = True

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str) -> str:
        trimmed = (v or "").strip()
        if not trimmed:
            raise ValueError("Title cannot be empty or whitespace only.")
        return trimmed

    @field_validator("description")
    @classmethod
    def validate_description(cls, v: str) -> str:
        trimmed = (v or "").strip()
        if is_blank_rich_text(trimmed):
            raise ValueError("Description cannot be empty or whitespace only.")
        return trimmed

    @field_validator("summary", "department", "branch", "target_role", "target_designation", mode="before")
    @classmethod
    def trim_strings(cls, v: str | None) -> str | None:
        return _trim_optional_str(v)

    @field_validator("category")
    @classmethod
    def validate_category(cls, v: str) -> str:
        trimmed = (v or "").strip()
        if not trimmed:
            raise ValueError("Category is required.")
        return trimmed

    @field_validator("priority")
    @classmethod
    def validate_priority(cls, v: str) -> str:
        norm = (v or "").strip().upper()
        if norm not in VALID_ANNOUNCEMENT_PRIORITIES:
            raise ValueError(
                f"Invalid priority '{v}'. Allowed values: {', '.join(sorted(VALID_ANNOUNCEMENT_PRIORITIES))}."
            )
        return norm

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str) -> str:
        norm = (v or "").strip().upper()
        if norm not in VALID_ANNOUNCEMENT_STATUSES:
            raise ValueError(
                f"Invalid status '{v}'. Allowed values: {', '.join(sorted(VALID_ANNOUNCEMENT_STATUSES))}."
            )
        return norm

    @field_validator("visibility")
    @classmethod
    def validate_visibility(cls, v: str) -> str:
        norm = (v or "").strip().upper()
        if norm == "ALL":
            norm = "ALL_EMPLOYEES"
        if norm not in VALID_VISIBILITY_SCOPES:
            raise ValueError(
                f"Invalid visibility '{v}'. Allowed values: {', '.join(sorted(VALID_VISIBILITY_SCOPES))}."
            )
        return norm

    @field_validator(
        "target_departments",
        "target_branches",
        "target_designations",
        "target_roles",
        "target_teams",
        "target_locations",
        mode="before",
    )
    @classmethod
    def clean_list_fields(cls, v: list[str] | None) -> list[str] | None:
        return _trim_str_list(v)

    @model_validator(mode="after")
    def validate_dates_and_audience(self) -> "AnnouncementCreate":
        if self.publish_date and self.expiry_date and self.expiry_date < self.publish_date:
            raise ValueError("expiry_date cannot be earlier than publish_date.")
        if self.publish_at and self.expires_at and self.expires_at <= self.publish_at:
            raise ValueError("expires_at must be later than publish_at.")
        vis = (self.visibility or "ALL_EMPLOYEES").upper()
        if vis == "DEPARTMENT" and not (self.department or self.target_departments):
            raise ValueError("Select at least one department for DEPARTMENT visibility.")
        if vis == "BRANCH" and not (self.branch or self.target_branches):
            raise ValueError("Select at least one branch for BRANCH visibility.")
        if vis == "ROLE" and not (self.target_role or self.target_roles):
            raise ValueError("Select at least one role for ROLE visibility.")
        if vis == "DESIGNATION" and not (self.target_designation or self.target_designations):
            raise ValueError("Select at least one designation for DESIGNATION visibility.")
        if vis == "TEAM" and not self.target_teams:
            raise ValueError("Select at least one team for TEAM visibility.")
        if vis == "LOCATION" and not (self.target_locations or self.branch or self.target_branches):
            raise ValueError("Select at least one location for LOCATION visibility.")
        if vis == "CUSTOM" and not (self.target_employee_ids or self.audience_groups):
            raise ValueError("Select at least one employee for CUSTOM visibility.")
        if vis == "MULTI" and not any(
            [
                self.department,
                self.target_departments,
                self.branch,
                self.target_branches,
                self.target_role,
                self.target_roles,
                self.target_designation,
                self.target_designations,
                self.target_teams,
                self.target_locations,
                self.target_employee_ids,
                self.audience_groups,
            ]
        ):
            raise ValueError("Select at least one audience group for MULTI visibility.")
        return self


class AnnouncementUpdate(BaseModel):
    """Partial update payload where omitted fields preserve existing persisted state."""

    title: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=100000)
    summary: str | None = Field(default=None, max_length=500)
    category: str | None = Field(default=None, max_length=80)
    category_id: uuid.UUID | None = None
    priority: str | None = Field(default=None, max_length=20)
    department: str | None = Field(default=None, max_length=120)
    branch: str | None = Field(default=None, max_length=120)
    visibility: str | None = Field(default=None, max_length=50)
    target_role: str | None = Field(default=None, max_length=100)
    target_designation: str | None = Field(default=None, max_length=120)
    target_employee_ids: list[uuid.UUID] | None = None
    target_departments: list[str] | None = None
    target_branches: list[str] | None = None
    target_designations: list[str] | None = None
    target_roles: list[str] | None = None
    target_teams: list[str] | None = None
    target_locations: list[str] | None = None
    audience_groups: dict[str, Any] | list[dict[str, Any]] | None = None
    publish_date: date | None = None
    publish_at: datetime | None = None
    expiry_date: date | None = None
    expires_at: datetime | None = None
    is_pinned: bool | None = None
    status: str | None = Field(default=None, max_length=30)
    require_acknowledgment: bool | None = None
    send_in_app_notification: bool | None = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str | None) -> str | None:
        if v is None:
            return None
        trimmed = v.strip()
        if not trimmed:
            raise ValueError("Title cannot be empty or whitespace only.")
        return trimmed

    @field_validator("description")
    @classmethod
    def validate_description(cls, v: str | None) -> str | None:
        if v is None:
            return None
        trimmed = v.strip()
        if is_blank_rich_text(trimmed):
            raise ValueError("Description cannot be empty or whitespace only.")
        return trimmed

    @field_validator("summary", "department", "branch", "target_role", "target_designation", mode="before")
    @classmethod
    def trim_strings(cls, v: str | None) -> str | None:
        return _trim_optional_str(v)

    @field_validator("category")
    @classmethod
    def validate_category(cls, v: str | None) -> str | None:
        if v is None:
            return None
        trimmed = v.strip()
        if not trimmed:
            raise ValueError("Category cannot be empty.")
        return trimmed

    @field_validator("priority")
    @classmethod
    def validate_priority(cls, v: str | None) -> str | None:
        if v is None:
            return None
        norm = v.strip().upper()
        if norm not in VALID_ANNOUNCEMENT_PRIORITIES:
            raise ValueError(
                f"Invalid priority '{v}'. Allowed values: {', '.join(sorted(VALID_ANNOUNCEMENT_PRIORITIES))}."
            )
        return norm

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str | None) -> str | None:
        if v is None:
            return None
        norm = v.strip().upper()
        if norm not in VALID_ANNOUNCEMENT_STATUSES:
            raise ValueError(
                f"Invalid status '{v}'. Allowed values: {', '.join(sorted(VALID_ANNOUNCEMENT_STATUSES))}."
            )
        return norm

    @field_validator("visibility")
    @classmethod
    def validate_visibility(cls, v: str | None) -> str | None:
        if v is None:
            return None
        norm = v.strip().upper()
        if norm == "ALL":
            norm = "ALL_EMPLOYEES"
        if norm not in VALID_VISIBILITY_SCOPES:
            raise ValueError(
                f"Invalid visibility '{v}'. Allowed values: {', '.join(sorted(VALID_VISIBILITY_SCOPES))}."
            )
        return norm

    @field_validator(
        "target_departments",
        "target_branches",
        "target_designations",
        "target_roles",
        "target_teams",
        "target_locations",
        mode="before",
    )
    @classmethod
    def clean_list_fields(cls, v: list[str] | None) -> list[str] | None:
        return _trim_str_list(v)


class AnnouncementScheduleRequest(BaseModel):
    publish_at: datetime
    expires_at: datetime | None = None
    send_in_app_notification: bool | None = None

    @model_validator(mode="after")
    def validate_window(self) -> "AnnouncementScheduleRequest":
        if self.expires_at and self.expires_at <= self.publish_at:
            raise ValueError("expires_at must be later than publish_at.")
        return self


class AnnouncementPinRequest(BaseModel):
    is_pinned: bool


class AnnouncementAcknowledgeRequest(BaseModel):
    note: str | None = Field(default=None, max_length=500)

    @field_validator("note", mode="before")
    @classmethod
    def trim_note(cls, v: str | None) -> str | None:
        return _trim_optional_str(v)


class AudiencePreviewRequest(BaseModel):
    visibility: str = Field(default="ALL_EMPLOYEES", max_length=50)
    department: str | None = Field(default=None, max_length=120)
    branch: str | None = Field(default=None, max_length=120)
    target_role: str | None = Field(default=None, max_length=100)
    target_designation: str | None = Field(default=None, max_length=120)
    target_employee_ids: list[uuid.UUID] | None = None
    target_departments: list[str] | None = None
    target_branches: list[str] | None = None
    target_designations: list[str] | None = None
    target_roles: list[str] | None = None
    target_teams: list[str] | None = None
    target_locations: list[str] | None = None
    audience_groups: dict[str, Any] | list[dict[str, Any]] | None = None

    @field_validator("visibility")
    @classmethod
    def validate_visibility(cls, v: str) -> str:
        norm = (v or "").strip().upper()
        if norm == "ALL":
            norm = "ALL_EMPLOYEES"
        if norm not in VALID_VISIBILITY_SCOPES:
            raise ValueError(
                f"Invalid visibility '{v}'. Allowed values: {', '.join(sorted(VALID_VISIBILITY_SCOPES))}."
            )
        return norm


class AudiencePreviewResponse(BaseModel):
    eligible_count: int
    sample_employees: list[dict[str, Any]] = Field(default_factory=list)
    team_scoped: bool = False


class AnnouncementResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID | None = None
    title: str
    description: str
    plain_description: str | None = None
    summary: str | None = None
    category: str
    category_id: uuid.UUID | None = None
    priority: str
    department: str | None = None
    branch: str | None = None
    visibility: str
    target_role: str | None = None
    target_designation: str | None = None
    target_employee_ids: list[uuid.UUID] | None = None
    target_departments: list[str] | None = None
    target_branches: list[str] | None = None
    target_designations: list[str] | None = None
    target_roles: list[str] | None = None
    target_teams: list[str] | None = None
    target_locations: list[str] | None = None
    audience_groups: dict[str, Any] | list[dict[str, Any]] | None = None
    publish_date: date
    publish_at: datetime | None = None
    expiry_date: date | None = None
    expires_at: datetime | None = None
    published_at: datetime | None = None
    is_pinned: bool
    pinned_at: datetime | None = None
    status: str
    require_acknowledgment: bool = False
    send_in_app_notification: bool = True
    notification_dispatched_at: datetime | None = None
    version: int = 1
    created_by: uuid.UUID
    scheduled_by: uuid.UUID | None = None
    published_by: uuid.UUID | None = None
    archived_at: datetime | None = None
    archived_by: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime | None = None
    organization_timezone: str = "Asia/Kolkata"
    author_name: str | None = None
    publisher: AnnouncementPublisherInfo | None = None
    is_read: bool | None = None
    read_at: datetime | None = None
    is_acknowledged: bool = False
    acknowledged_at: datetime | None = None
    pending_acknowledgment: bool = False
    attachments: list[AnnouncementAttachmentResponse] = Field(default_factory=list)
    read_count: int = 0
    acknowledged_count: int = 0
    eligible_count: int = 0


class PaginationMeta(BaseModel):
    page: int
    limit: int
    total: int
    total_pages: int
    has_next: bool
    has_prev: bool


class PaginatedAnnouncementsResponse(BaseModel):
    items: list[AnnouncementResponse]
    pagination: PaginationMeta
    unread_count: int = 0
    pending_acknowledgment_count: int = 0
    organization_timezone: str = "Asia/Kolkata"


class AnnouncementStatsResponse(BaseModel):
    total_count: int
    published_count: int
    scheduled_count: int
    draft_count: int
    expired_count: int
    archived_count: int
    pinned_count: int
    urgent_count: int
    unread_count: int
    pending_acknowledgments_count: int
    require_acknowledgment_count: int


class AnnouncementEngagementEmployeeRow(BaseModel):
    employee_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    employee_code: str | None = None
    full_name: str
    department: str | None = None
    branch: str | None = None
    designation: str | None = None
    is_read: bool
    read_at: datetime | None = None
    is_acknowledged: bool
    acknowledged_at: datetime | None = None
    acknowledgment_note: str | None = None


class AnnouncementEngagementResponse(BaseModel):
    announcement_id: uuid.UUID
    version: int
    require_acknowledgment: bool
    eligible_count: int
    read_count: int
    unread_count: int
    read_percentage: float
    acknowledged_count: int
    pending_acknowledgment_count: int
    acknowledgment_percentage: float
    recipients: list[AnnouncementEngagementEmployeeRow]


class AnnouncementAuditLogResponse(BaseModel):
    id: uuid.UUID
    announcement_id: uuid.UUID
    actor_user_id: uuid.UUID | None = None
    actor_name: str | None = None
    action: str
    previous_status: str | None = None
    updated_status: str | None = None
    changed_fields: dict[str, Any] | None = None
    request_id: str | None = None
    created_at: datetime


class CompanyNewsCreate(BaseModel):
    headline: str = Field(..., min_length=1, max_length=255)
    summary: str = Field(..., min_length=1)
    content: str = Field(..., min_length=1)
    cover_image: str | None = Field(default=None, max_length=500)
    category: str = Field(..., min_length=1, max_length=100)
    department: str | None = Field(default=None, max_length=120)
    publish_date: date
    expiry_date: date | None = None
    status: str = Field(default="DRAFT", max_length=30)


class CompanyNewsResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    headline: str
    summary: str
    content: str
    cover_image: str | None
    category: str
    author_id: uuid.UUID
    department: str | None
    publish_date: date
    expiry_date: date | None
    status: str
    views_count: int
    created_at: datetime


class CompanyEventCreate(BaseModel):
    event_title: str = Field(..., min_length=1, max_length=255)
    description: str = Field(..., min_length=1)
    event_type: str = Field(..., min_length=1, max_length=50)
    start_date: date
    end_date: date
    start_time: time
    end_time: time
    location: str | None = Field(default=None, max_length=255)
    meeting_link: str | None = Field(default=None, max_length=500)
    department: str | None = Field(default=None, max_length=120)
    branch: str | None = Field(default=None, max_length=120)
    max_participants: int | None = None
    registration_required: bool = False
    status: str = Field(default="SCHEDULED", max_length=30)


class CompanyEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    event_title: str
    description: str
    event_type: str
    start_date: date
    end_date: date
    start_time: time
    end_time: time
    location: str | None
    meeting_link: str | None
    organizer_id: uuid.UUID
    department: str | None
    branch: str | None
    max_participants: int | None
    registration_required: bool
    status: str
    created_at: datetime


class OptionCreate(BaseModel):
    option_text: str = Field(..., min_length=1, max_length=255)


class OptionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    poll_id: uuid.UUID
    option_text: str


class PollCreate(BaseModel):
    question: str = Field(..., min_length=1, max_length=500)
    description: str | None = None
    start_date: date
    end_date: date
    allow_multiple_selection: bool = False
    anonymous_voting: bool = False
    target_audience: str | None = Field(default=None, max_length=50)
    options: list[OptionCreate] = Field(..., min_length=2)


class PollResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    question: str
    description: str | None
    start_date: date
    end_date: date
    allow_multiple_selection: bool
    anonymous_voting: bool
    target_audience: str | None
    status: str
    created_by: uuid.UUID
    created_at: datetime
    options: list[OptionResponse] = []


class AnnouncementAnalytics(BaseModel):
    views_count: int
    read_percentage: float
    unread_employees_count: int


class PollAnalytics(BaseModel):
    total_votes: int
    participation_rate: float
    option_counts: dict[str, int]


class EventAnalytics(BaseModel):
    registrations_count: int
    max_limit: int | None
    attendance_rate: float


class CommunicationDashboardView(BaseModel):
    pinned_announcements: list[AnnouncementResponse]
    recent_announcements: list[AnnouncementResponse]
    company_news: list[CompanyNewsResponse]
    upcoming_events: list[CompanyEventResponse]
    active_polls: list[PollResponse]
    unread_announcements_count: int = 0
    pending_acknowledgments_count: int = 0
    organization_timezone: str = "Asia/Kolkata"
