"""Pydantic v2 schemas for the Calendar Management module."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Literal
import uuid

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

EVENT_TYPE_VALUES = {
    "Holiday",
    "Meeting",
    "Birthday",
    "Work Anniversary",
    "Company Event",
    "Training",
    "Town Hall",
    "Payroll Day",
    "Leave Reminder",
    "Recruitment Event",
    "Other",
}

VISIBILITY_VALUES = {"PUBLIC", "DEPARTMENT_ONLY", "PRIVATE"}
STATUS_VALUES = {"DRAFT", "PUBLISHED", "CANCELLED", "COMPLETED"}
HOLIDAY_TYPE_VALUES = {
    "NATIONAL",
    "REGIONAL",
    "COMPANY_HOLIDAY",
    "COMPANY",
    "OPTIONAL",
    "RESTRICTED",
    "FLOATING",
    "STATUTORY",
    "PUBLIC",
}
OPTIONAL_HOLIDAY_TYPES = {"OPTIONAL", "RESTRICTED", "FLOATING"}
MEETING_MODE_VALUES = {"ONLINE", "OFFLINE", "HYBRID"}
MEETING_STATUS_VALUES = {"SCHEDULED", "COMPLETED", "CANCELLED"}


def _clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    if "\x00" in value:
        raise ValueError("Input cannot contain null bytes.")
    cleaned = value.strip()
    return cleaned or None


def _clean_required_text(value: str, field_name: str = "Value") -> str:
    if "\x00" in value:
        raise ValueError(f"{field_name} cannot contain null bytes.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be blank.")
    return cleaned


# ---------------------------------------------------------------------------
# Calendar Event Schemas
# ---------------------------------------------------------------------------

class CalendarEventCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    title: str = Field(..., min_length=1, max_length=150)
    description: str = Field(..., min_length=1)
    event_type: str = Field(..., description="Event Type")
    start_date: date
    end_date: date
    start_time: time | None = None
    end_time: time | None = None
    location: str | None = Field(None, max_length=255)
    meeting_link: str | None = Field(None, max_length=500)
    department: str | None = Field(None, max_length=100)
    branch: str | None = Field(None, max_length=100)
    visibility: str = "PUBLIC"
    status: str = "DRAFT"

    # Reminder configuration (minutes before event starts, e.g. [15, 60])
    reminder_minutes: list[int] = Field([], description="Minutes before event to trigger reminders")

    @field_validator("event_type")
    @classmethod
    def validate_event_type(cls, v: str) -> str:
        if v not in EVENT_TYPE_VALUES:
            raise ValueError(f"event_type must be one of: {', '.join(EVENT_TYPE_VALUES)}")
        return v

    @field_validator("visibility")
    @classmethod
    def validate_visibility(cls, v: str) -> str:
        v = v.upper()
        if v not in VISIBILITY_VALUES:
            raise ValueError("visibility must be PUBLIC, DEPARTMENT_ONLY, or PRIVATE")
        return v

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str) -> str:
        v = v.upper()
        if v not in STATUS_VALUES:
            raise ValueError("status must be DRAFT, PUBLISHED, CANCELLED, or COMPLETED")
        return v

    @model_validator(mode="after")
    def validate_dates(self) -> CalendarEventCreate:
        if self.end_date < self.start_date:
            raise ValueError("end_date cannot be before start_date.")
        return self


class CalendarEventUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    title: str | None = Field(None, min_length=1, max_length=150)
    description: str | None = None
    event_type: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    location: str | None = Field(None, max_length=255)
    meeting_link: str | None = Field(None, max_length=500)
    department: str | None = Field(None, max_length=100)
    branch: str | None = Field(None, max_length=100)
    visibility: str | None = None
    status: str | None = None

    @field_validator("event_type")
    @classmethod
    def validate_event_type(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if v not in EVENT_TYPE_VALUES:
            raise ValueError(f"event_type must be one of: {', '.join(EVENT_TYPE_VALUES)}")
        return v


class CalendarEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    description: str
    event_type: str
    start_date: date
    end_date: date
    start_time: time | None
    end_time: time | None
    location: str | None
    meeting_link: str | None
    department: str | None
    branch: str | None
    visibility: str
    status: str
    created_by: uuid.UUID | None
    created_at: datetime


# ---------------------------------------------------------------------------
# Holiday Schemas
# ---------------------------------------------------------------------------

class HolidayCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    holiday_name: str = Field(
        ...,
        min_length=1,
        max_length=150,
        validation_alias=AliasChoices("holiday_name", "name", "title"),
    )
    holiday_date: date = Field(
        ...,
        validation_alias=AliasChoices("holiday_date", "date"),
    )
    holiday_type: str = Field(
        default="COMPANY_HOLIDAY",
        validation_alias=AliasChoices("holiday_type", "type"),
        description="NATIONAL | REGIONAL | COMPANY_HOLIDAY | COMPANY | OPTIONAL | RESTRICTED | FLOATING",
    )
    branch_id: uuid.UUID | None = None
    branch: str | None = Field(default=None, max_length=100)
    country: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    department: str | None = Field(default=None, max_length=100)
    description: str | None = Field(default=None, max_length=1000)
    color: str | None = Field(default=None, max_length=50)
    notes: str | None = Field(default=None, max_length=1000)
    is_recurring: bool = False
    is_optional: bool | None = None

    @field_validator("holiday_name")
    @classmethod
    def validate_holiday_name(cls, v: str) -> str:
        return _clean_required_text(v, "holiday_name")

    @field_validator("holiday_type")
    @classmethod
    def validate_holiday_type(cls, v: str) -> str:
        cleaned = _clean_required_text(v, "holiday_type").upper().replace("-", "_").replace(" ", "_")
        if cleaned == "COMPANY":
            cleaned = "COMPANY_HOLIDAY"
        if cleaned not in HOLIDAY_TYPE_VALUES:
            raise ValueError(
                "holiday_type must be one of: NATIONAL, REGIONAL, COMPANY_HOLIDAY, OPTIONAL, RESTRICTED, FLOATING"
            )
        return cleaned

    @field_validator("branch", "country", "state", "department", "description", "color", "notes")
    @classmethod
    def sanitize_optional_strings(cls, v: str | None) -> str | None:
        return _clean_optional_text(v)

    @model_validator(mode="after")
    def finalize_optional_flag(self) -> HolidayCreate:
        if not self.description and self.notes:
            self.description = self.notes
        if self.is_optional is None:
            self.is_optional = self.holiday_type in OPTIONAL_HOLIDAY_TYPES
        elif self.is_optional is False and self.holiday_type in OPTIONAL_HOLIDAY_TYPES:
            # Explicit contradiction safeguard: OPTIONAL holiday type implies optional behavior unless COMPANY/NATIONAL/REGIONAL
            raise ValueError("holiday_type OPTIONAL/RESTRICTED/FLOATING requires is_optional=true.")
        return self


class HolidayUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    holiday_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=150,
        validation_alias=AliasChoices("holiday_name", "name", "title"),
    )
    holiday_date: date | None = Field(
        default=None,
        validation_alias=AliasChoices("holiday_date", "date"),
    )
    holiday_type: str | None = Field(
        default=None,
        validation_alias=AliasChoices("holiday_type", "type"),
    )
    branch_id: uuid.UUID | None = None
    branch: str | None = Field(default=None, max_length=100)
    country: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    department: str | None = Field(default=None, max_length=100)
    description: str | None = Field(default=None, max_length=1000)
    color: str | None = Field(default=None, max_length=50)
    notes: str | None = Field(default=None, max_length=1000)
    is_recurring: bool | None = None
    is_optional: bool | None = None

    @field_validator("holiday_name")
    @classmethod
    def validate_holiday_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _clean_required_text(v, "holiday_name")

    @field_validator("holiday_type")
    @classmethod
    def validate_holiday_type(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = _clean_required_text(v, "holiday_type").upper().replace("-", "_").replace(" ", "_")
        if cleaned == "COMPANY":
            cleaned = "COMPANY_HOLIDAY"
        if cleaned not in HOLIDAY_TYPE_VALUES:
            raise ValueError(
                "holiday_type must be one of: NATIONAL, REGIONAL, COMPANY_HOLIDAY, OPTIONAL, RESTRICTED, FLOATING"
            )
        return cleaned

    @field_validator("branch", "country", "state", "department", "description", "color", "notes")
    @classmethod
    def sanitize_optional_strings(cls, v: str | None) -> str | None:
        return _clean_optional_text(v)

    @model_validator(mode="after")
    def map_notes_to_description(self) -> HolidayUpdate:
        if self.description is None and self.notes is not None:
            self.description = self.notes
        return self


class HolidayResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    holiday_name: str
    holiday_date: date
    holiday_type: str
    branch_id: uuid.UUID | None = None
    branch: str | None = None
    country: str | None = None
    state: str | None = None
    department: str | None = None
    description: str | None = None
    is_recurring: bool
    is_optional: bool = False
    is_archived: bool = False
    archived_at: datetime | None = None
    archived_by: uuid.UUID | None = None
    created_by: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime | None = None
    projected_date: date | None = None
    selection_status: str | None = None


class HolidayImportRow(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    holiday_date: date = Field(..., validation_alias=AliasChoices("holiday_date", "date"))
    holiday_name: str = Field(
        ...,
        min_length=1,
        max_length=150,
        validation_alias=AliasChoices("holiday_name", "name", "title"),
    )
    holiday_type: str = Field(
        default="COMPANY_HOLIDAY",
        validation_alias=AliasChoices("holiday_type", "type"),
    )
    branch_id: uuid.UUID | None = None
    branch: str | None = Field(default=None, max_length=100)
    country: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    department: str | None = Field(default=None, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    color: str | None = Field(default=None, max_length=50)
    notes: str | None = Field(default=None, max_length=1000)
    is_recurring: bool = False
    is_optional: bool | None = None

    @field_validator("holiday_name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        return _clean_required_text(v, "holiday_name")

    @field_validator("holiday_type")
    @classmethod
    def validate_type(cls, v: str) -> str:
        cleaned = _clean_required_text(v, "holiday_type").upper().replace("-", "_").replace(" ", "_")
        if cleaned == "COMPANY":
            cleaned = "COMPANY_HOLIDAY"
        if cleaned not in HOLIDAY_TYPE_VALUES:
            raise ValueError(f"Unsupported holiday_type '{v}'.")
        return cleaned

    @field_validator("branch", "country", "state", "department", "description", "color", "notes")
    @classmethod
    def sanitize_strings(cls, v: str | None) -> str | None:
        return _clean_optional_text(v)

    @model_validator(mode="after")
    def finalize_optional_flag(self) -> HolidayImportRow:
        if not self.description and self.notes:
            self.description = self.notes
        if self.is_optional is None:
            self.is_optional = self.holiday_type in OPTIONAL_HOLIDAY_TYPES
        return self


class HolidayImportRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    holidays: list[HolidayImportRow] = Field(..., min_length=1, max_length=2000)
    mode: Literal["atomic", "partial"] = "atomic"
    update_existing: bool = False
    idempotency_key: str | None = Field(default=None, max_length=128)


class HolidayImportResult(BaseModel):
    created: int
    updated: int
    skipped: int
    failed: int = 0
    rolled_back: bool = False
    errors: list[dict] = Field(default_factory=list)


class HolidayOptionalSelectRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    holiday_id: uuid.UUID | None = None
    reason: str | None = Field(default=None, max_length=500)

    @field_validator("reason")
    @classmethod
    def sanitize_reason(cls, v: str | None) -> str | None:
        return _clean_optional_text(v)


class HolidayOptionalReviewRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    status: Literal["APPROVED", "REJECTED"]
    review_note: str | None = Field(default=None, max_length=500)

    @field_validator("review_note")
    @classmethod
    def sanitize_note(cls, v: str | None) -> str | None:
        return _clean_optional_text(v)


class HolidayOptionalSelectionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_id: uuid.UUID
    employee_id: uuid.UUID
    employee_name: str | None = None
    holiday_id: uuid.UUID
    holiday_name: str | None = None
    holiday_date: date | None = None
    holiday_year: int
    status: str
    reason: str | None = None
    selected_by: uuid.UUID | None = None
    reviewed_by: uuid.UUID | None = None
    reviewed_at: datetime | None = None
    review_note: str | None = None
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Meeting Schemas
# ---------------------------------------------------------------------------

class MeetingParticipantResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_id: uuid.UUID
    employee_name: str = Field(..., validation_alias="employee_name")


class MeetingCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    meeting_title: str = Field(..., min_length=1, max_length=150)
    agenda: str | None = None
    meeting_mode: str = "ONLINE"
    meeting_link: str | None = Field(None, max_length=500)
    office_location: str | None = Field(None, max_length=255)
    meeting_date: date
    start_time: time
    end_time: time

    # List of Employee Profile UUIDs (not user IDs)
    participant_employee_ids: list[uuid.UUID] = Field([], description="Invite employee profile UUIDs")

    @field_validator("meeting_mode")
    @classmethod
    def validate_mode(cls, v: str) -> str:
        v = v.upper()
        if v not in MEETING_MODE_VALUES:
            raise ValueError("meeting_mode must be ONLINE, OFFLINE, or HYBRID")
        return v

    @model_validator(mode="after")
    def validate_times(self) -> MeetingCreate:
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time.")
        return self


class MeetingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    meeting_title: str
    agenda: str | None
    organizer_id: uuid.UUID
    meeting_mode: str
    meeting_link: str | None
    office_location: str | None
    meeting_date: date
    start_time: time
    end_time: time
    status: str
    created_at: datetime


# ---------------------------------------------------------------------------
# Birthday & Anniversary Briefs
# ---------------------------------------------------------------------------

class BirthdayListItem(BaseModel):
    employee_name: str
    department: str
    designation: str
    age: int


class AnniversaryListItem(BaseModel):
    employee_name: str
    department: str
    years_completed: int


# ---------------------------------------------------------------------------
# Dashboard View
# ---------------------------------------------------------------------------

class CalendarDashboardView(BaseModel):
    today_events: list[CalendarEventResponse]
    upcoming_holidays: list[HolidayResponse]
    upcoming_birthdays: list[BirthdayListItem]
    upcoming_anniversaries: list[AnniversaryListItem]
    today_meetings: list[MeetingResponse]
    upcoming_company_events: list[CalendarEventResponse]
    department_events: list[CalendarEventResponse]
