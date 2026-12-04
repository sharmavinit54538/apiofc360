"""Pydantic schemas for Shift Management & Roster APIs."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.attendance.utils.time_parse import InvalidTimeFormatError, parse_time_str

VALID_WORKING_DAYS = {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}
_DAY_ORDER = {d: i for i, d in enumerate(["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])}

VALID_SHIFT_TYPES = (
    "DAY",
    "NIGHT",
    "MORNING",
    "EVENING",
    "OVERTIME",
    "ROTATION",
    "HOLIDAY",
    "OFF",
    "WEEKLY_OFF",
    "LEAVE",
    "TRAINING",
    "WFH",
)


def _norm_working_days(v: List[str]) -> List[str]:
    if not v:
        raise ValueError("At least one working day must be selected.")
    normalized: List[str] = []
    for d in v:
        clean = str(d).strip().capitalize()[:3]
        if clean not in VALID_WORKING_DAYS:
            raise ValueError(f"Invalid weekday: {d}. Must be one of {sorted(VALID_WORKING_DAYS)}.")
        normalized.append(clean)
    if len(normalized) != len(set(normalized)):
        raise ValueError("working_days cannot contain duplicates.")
    return sorted(normalized, key=lambda x: _DAY_ORDER[x])


def _compute_duration_minutes(start_str: str, end_str: str) -> int:
    start = parse_time_str(start_str)
    end = parse_time_str(end_str)
    s_min = start.hour * 60 + start.minute
    e_min = end.hour * 60 + end.minute
    if e_min <= s_min:
        return (24 * 60 - s_min) + e_min
    return e_min - s_min


# ─────────────────────────────────────────────────────────────────────────────
# Shift Schemas
# ─────────────────────────────────────────────────────────────────────────────


class ShiftBase(BaseModel):
    """Base shift fields."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=100)
    code: Optional[str] = Field(None, min_length=2, max_length=20)
    start_time: str = Field(..., description="Shift start time in HH:MM, H:MM, HH:MM AM/PM format")
    end_time: str = Field(..., description="Shift end time in HH:MM, H:MM, HH:MM AM/PM format")
    grace_period_minutes: int = Field(15, ge=0, le=120)
    break_duration_minutes: int = Field(60, ge=0, le=180)
    is_night_shift: bool = False
    night_premium_percent: float = Field(0.0, ge=0, le=100)
    working_days: List[str] = Field(default_factory=lambda: ["Mon", "Tue", "Wed", "Thu", "Fri"])
    is_active: bool = True
    is_default: bool = False
    color: Optional[str] = Field(None, pattern=r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$")
    description: Optional[str] = Field(None, max_length=500)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("Shift name cannot be blank.")
        return clean

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        clean = v.strip().upper()
        if not clean:
            return None
        import re
        if not re.match(r"^[A-Z0-9_-]{2,20}$", clean):
            raise ValueError("code must match ^[A-Z0-9_-]{2,20}$.")
        return clean

    @field_validator("start_time", "end_time")
    @classmethod
    def validate_and_normalize_time(cls, v: str) -> str:
        """Validate and normalize time to HH:MM format."""
        try:
            parsed = parse_time_str(v)
            return parsed.strftime("%H:%M")
        except InvalidTimeFormatError as exc:
            raise ValueError(str(exc))

    @field_validator("working_days")
    @classmethod
    def validate_working_days(cls, v: List[str]) -> List[str]:
        return _norm_working_days(v)

    @field_validator("night_premium_percent")
    @classmethod
    def validate_night_premium(cls, v: float, info) -> float:
        if info.data.get("is_night_shift") is False and v > 0:
            return 0.0
        return v

    @model_validator(mode="after")
    def validate_shift_times(self) -> "ShiftBase":
        start = parse_time_str(self.start_time)
        end = parse_time_str(self.end_time)
        if start == end:
            raise ValueError("start_time must be different from end_time.")
        duration = _compute_duration_minutes(self.start_time, self.end_time)
        if duration < 60 or duration > 960:
            raise ValueError("Shift duration must be between 60 minutes (1h) and 960 minutes (16h).")
        if self.break_duration_minutes >= duration:
            raise ValueError("break_duration_minutes must be less than total shift duration.")
        net_minutes = duration - self.break_duration_minutes
        if self.grace_period_minutes > net_minutes:
            raise ValueError("grace_period_minutes cannot exceed net shift working minutes.")
        if self.is_default and not self.is_active:
            raise ValueError("Default shift cannot be created as inactive.")
        return self


class ShiftCreate(ShiftBase):
    """Schema for creating a new shift."""
    pass


class ShiftUpdate(BaseModel):
    """Schema for updating a shift (all fields optional)."""

    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, min_length=1, max_length=100)
    code: Optional[str] = Field(None, min_length=2, max_length=20)
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    grace_period_minutes: Optional[int] = Field(None, ge=0, le=120)
    break_duration_minutes: Optional[int] = Field(None, ge=0, le=180)
    is_night_shift: Optional[bool] = None
    night_premium_percent: Optional[float] = Field(None, ge=0, le=100)
    working_days: Optional[List[str]] = None
    is_active: Optional[bool] = None
    is_default: Optional[bool] = None
    color: Optional[str] = Field(None, pattern=r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$")
    description: Optional[str] = Field(None, max_length=500)
    effective_from: Optional[date] = Field(
        None,
        description="Effective date for new timing/policy version (defaults to company today).",
    )
    change_reason: Optional[str] = Field(None, max_length=500)
    allow_retroactive: bool = Field(
        False,
        description="Explicit flag required (with admin role) when editing an unlocked historical date.",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        clean = v.strip()
        if not clean:
            raise ValueError("Shift name cannot be blank.")
        return clean

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        clean = v.strip().upper()
        import re
        if not re.match(r"^[A-Z0-9_-]{2,20}$", clean):
            raise ValueError("code must match ^[A-Z0-9_-]{2,20}$.")
        return clean

    @field_validator("start_time", "end_time")
    @classmethod
    def validate_and_normalize_time(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        try:
            parsed = parse_time_str(v)
            return parsed.strftime("%H:%M")
        except InvalidTimeFormatError as exc:
            raise ValueError(str(exc))

    @field_validator("working_days")
    @classmethod
    def validate_working_days(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        if v is None:
            return None
        return _norm_working_days(v)

    @field_validator("night_premium_percent")
    @classmethod
    def validate_night_premium(cls, v: Optional[float], info) -> Optional[float]:
        if v is not None and info.data.get("is_night_shift") is False and v > 0:
            return 0.0
        return v

    @model_validator(mode="after")
    def validate_update_pairings(self) -> "ShiftUpdate":
        if self.start_time is not None and self.end_time is not None:
            if parse_time_str(self.start_time) == parse_time_str(self.end_time):
                raise ValueError("start_time must be different from end_time.")
            duration = _compute_duration_minutes(self.start_time, self.end_time)
            if duration < 60 or duration > 960:
                raise ValueError("Shift duration must be between 60 minutes (1h) and 960 minutes (16h).")
            if self.break_duration_minutes is not None and self.break_duration_minutes >= duration:
                raise ValueError("break_duration_minutes must be less than total shift duration.")
        return self


class ShiftVersionResponse(BaseModel):
    """Historical effective-dated shift configuration snapshot."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    shift_id: uuid.UUID
    version_number: int
    effective_from: date
    effective_to: Optional[date] = None
    code: str
    name: str
    start_time: str
    end_time: str
    is_overnight: bool
    duration_minutes: int
    break_duration_minutes: int
    grace_period_minutes: int
    work_hours: float
    is_night_shift: bool
    night_premium_percent: float
    working_days: List[str]
    is_active: bool = True
    created_by: Optional[uuid.UUID] = None
    change_reason: Optional[str] = None
    created_at: datetime


class ShiftResponse(BaseModel):
    """Full shift response."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    code: str
    start_time: str
    end_time: str
    is_overnight: bool
    duration_minutes: int
    work_hours: float
    grace_period_minutes: int
    break_duration_minutes: int
    is_night_shift: bool
    night_premium_percent: float
    working_days: List[str]
    is_active: bool
    is_default: bool
    version: int = 1
    color: Optional[str]
    description: Optional[str]
    assigned_employees_count: int
    created_at: datetime
    updated_at: datetime


class ShiftMinimalResponse(BaseModel):
    """Minimal shift for /options endpoint."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    code: str
    start_time: str
    end_time: str
    is_overnight: bool


class ShiftListResponse(BaseModel):
    """Paginated shift list response."""

    items: List[ShiftResponse]
    total: int
    page: int
    limit: int


# ─────────────────────────────────────────────────────────────────────────────
# Shift Assignment Schemas
# ─────────────────────────────────────────────────────────────────────────────


class ShiftAssignRequest(BaseModel):
    """Request to assign shift to employees."""

    model_config = ConfigDict(extra="forbid")

    employee_ids: List[uuid.UUID] = Field(..., min_length=1, max_length=500)
    effective_date: date
    effective_to: Optional[date] = None
    notes: Optional[str] = Field(None, max_length=500)
    strict_conflicts: bool = Field(
        False,
        description="If true, fail the entire request with HTTP 409 on any overlap/invalid employee.",
    )

    @model_validator(mode="after")
    def validate_dates_and_ids(self) -> "ShiftAssignRequest":
        if self.effective_to is not None and self.effective_to < self.effective_date:
            raise ValueError("effective_to must be greater than or equal to effective_date.")
        self.employee_ids = list(dict.fromkeys(self.employee_ids))
        return self


class ShiftReassignDeleteRequest(BaseModel):
    """Optional payload when deleting a shift with reassignment."""

    model_config = ConfigDict(extra="forbid")

    reassign_to: Optional[uuid.UUID] = None


class ShiftAssignSkipped(BaseModel):
    employee_id: uuid.UUID
    reason: str
    detail: Optional[str] = None


class ShiftAssignResponse(BaseModel):
    assigned_count: int
    skipped: List[ShiftAssignSkipped]
    effective_date: date
    effective_to: Optional[date] = None


class AssignedEmployeeResponse(BaseModel):
    """Paginated assigned employees response."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_id: str
    first_name: str
    last_name: str
    department: str
    designation: str
    branch: Optional[str]
    effective_from: date
    effective_to: Optional[date]


class AssignedEmployeesListResponse(BaseModel):
    items: List[AssignedEmployeeResponse]
    total: int
    page: int
    limit: int


# ─────────────────────────────────────────────────────────────────────────────
# Shift Change Request Schemas
# ─────────────────────────────────────────────────────────────────────────────


class ShiftChangeRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requested_shift_id: uuid.UUID
    effective_date: Optional[date] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    target_roster_entry_id: Optional[uuid.UUID] = None
    reason: str = Field(..., min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, v: str) -> str:
        clean = v.strip()
        if len(clean) < 3:
            raise ValueError("reason must be at least 3 non-whitespace characters.")
        return clean

    @model_validator(mode="after")
    def validate_date_bounds(self) -> "ShiftChangeRequestCreate":
        eff = self.effective_date or self.start_date
        if eff is None:
            raise ValueError("Either effective_date or start_date is required.")
        self.effective_date = eff
        self.start_date = eff
        if self.end_date is not None and self.end_date < eff:
            raise ValueError("end_date must be greater than or equal to start_date/effective_date.")
        return self


class ShiftChangeRequestResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_id: uuid.UUID
    employee_name: Optional[str] = None
    current_shift_id: Optional[uuid.UUID] = None
    current_shift_name: Optional[str] = None
    requested_shift_id: uuid.UUID
    requested_shift_name: Optional[str] = None
    effective_date: date
    end_date: Optional[date] = None
    reason: str
    status: str
    reviewed_by: Optional[uuid.UUID] = None
    reviewed_at: Optional[datetime] = None
    review_note: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class ShiftChangeRequestListResponse(BaseModel):
    items: List[ShiftChangeRequestResponse]
    total: int
    page: int
    limit: int


class ShiftChangeRequestAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: Optional[str] = Field(None, max_length=500)


class ShiftChangeRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(..., min_length=1, max_length=500)


# ─────────────────────────────────────────────────────────────────────────────
# Roster Schemas (Strict validation + lifecycle + bulk + CSV import)
# ─────────────────────────────────────────────────────────────────────────────


class RosterEntryBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: uuid.UUID
    shift_date: date = Field(..., alias="shift_date")
    plan_id: Optional[uuid.UUID] = None
    shift_id: Optional[uuid.UUID] = None
    shift_type: Optional[Literal[
        "DAY", "NIGHT", "MORNING", "EVENING", "OVERTIME",
        "ROTATION", "HOLIDAY", "OFF", "WEEKLY_OFF", "LEAVE", "TRAINING", "WFH",
    ]] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    break_duration_minutes: Optional[int] = Field(None, ge=0, le=180)
    work_location: Optional[str] = Field(None, max_length=150)
    notes: Optional[str] = Field(None, max_length=1000)
    override_conflict: bool = False
    override_reason: Optional[str] = Field(None, max_length=500)
    publish_immediately: bool = Field(
        False,
        description="Admin-only explicit flag to create directly under a published/approved plan.",
    )
    replace_existing: bool = Field(
        False,
        description="Explicit flag required to replace an existing entry instead of returning HTTP 409.",
    )

    @model_validator(mode="before")
    @classmethod
    def coerce_legacy_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            d = dict(data)
            if "shift_date" not in d and "date" in d:
                d["shift_date"] = d.pop("date")
            if "work_location" not in d and "location" in d:
                d["work_location"] = d.pop("location")
            if "break_duration_minutes" not in d and "break_time" in d:
                raw_bt = d.pop("break_time")
                if raw_bt is not None:
                    d["break_duration_minutes"] = int(round(float(raw_bt) * 60)) if float(raw_bt) <= 10 else int(raw_bt)
            if "shift_type" in d and isinstance(d["shift_type"], str):
                d["shift_type"] = d["shift_type"].strip().upper().replace(" ", "_").replace("-", "_")
            return d
        return data

    @field_validator("start_time", "end_time")
    @classmethod
    def validate_time(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        try:
            parsed = parse_time_str(v)
            return parsed.strftime("%H:%M")
        except InvalidTimeFormatError as exc:
            raise ValueError(str(exc))

    @model_validator(mode="after")
    def validate_times_and_override(self) -> "RosterEntryBase":
        is_off = self.shift_type in ("OFF", "WEEKLY_OFF", "HOLIDAY", "LEAVE")
        if is_off:
            self.start_time = None
            self.end_time = None
        else:
            if (self.start_time is None) != (self.end_time is None):
                raise ValueError("start_time and end_time must be provided together or both omitted.")
            if self.start_time and self.end_time:
                if parse_time_str(self.start_time) == parse_time_str(self.end_time):
                    raise ValueError("start_time must be different from end_time.")
                dur = _compute_duration_minutes(self.start_time, self.end_time)
                if dur < 60 or dur > 960:
                    raise ValueError("Roster shift duration must be between 60 minutes and 960 minutes.")
                if self.break_duration_minutes is not None and self.break_duration_minutes >= dur:
                    raise ValueError("break_duration_minutes must be less than shift duration.")
        if self.override_conflict and not (self.override_reason and len(self.override_reason.strip()) >= 5):
            raise ValueError("override_reason (at least 5 chars) is required when override_conflict is true.")
        return self


class RosterEntryCreate(RosterEntryBase):
    pass


class RosterEntryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shift_date: Optional[date] = None
    shift_id: Optional[uuid.UUID] = None
    shift_type: Optional[Literal[
        "DAY", "NIGHT", "MORNING", "EVENING", "OVERTIME",
        "ROTATION", "HOLIDAY", "OFF", "WEEKLY_OFF", "LEAVE", "TRAINING", "WFH",
    ]] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    break_duration_minutes: Optional[int] = Field(None, ge=0, le=180)
    work_location: Optional[str] = Field(None, max_length=150)
    notes: Optional[str] = Field(None, max_length=1000)
    expected_version: Optional[int] = Field(None, ge=1, description="Optimistic locking version check.")
    override_conflict: bool = False
    override_reason: Optional[str] = Field(None, max_length=500)
    reason: Optional[str] = Field(None, max_length=500)

    @model_validator(mode="before")
    @classmethod
    def coerce_legacy_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            d = dict(data)
            if "shift_date" not in d and "date" in d:
                d["shift_date"] = d.pop("date")
            if "work_location" not in d and "location" in d:
                d["work_location"] = d.pop("location")
            if "expected_version" not in d and "version" in d:
                d["expected_version"] = d.pop("version")
            if "shift_type" in d and isinstance(d["shift_type"], str):
                d["shift_type"] = d["shift_type"].strip().upper().replace(" ", "_").replace("-", "_")
            return d
        return data

    @field_validator("start_time", "end_time")
    @classmethod
    def validate_time(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        try:
            return parse_time_str(v).strftime("%H:%M")
        except InvalidTimeFormatError as exc:
            raise ValueError(str(exc))

    @model_validator(mode="after")
    def validate_pairing(self) -> "RosterEntryUpdate":
        if self.start_time and self.end_time:
            if parse_time_str(self.start_time) == parse_time_str(self.end_time):
                raise ValueError("start_time must be different from end_time.")
            dur = _compute_duration_minutes(self.start_time, self.end_time)
            if dur < 60 or dur > 960:
                raise ValueError("Roster shift duration must be between 60 minutes and 960 minutes.")
        if self.override_conflict and not (self.override_reason and len(self.override_reason.strip()) >= 5):
            raise ValueError("override_reason (at least 5 chars) is required when override_conflict is true.")
        return self


class RosterBulkCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_ids: List[uuid.UUID] = Field(..., min_length=1, max_length=500)
    dates: Optional[List[date]] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    plan_id: Optional[uuid.UUID] = None
    shift_id: Optional[uuid.UUID] = None
    shift_type: Optional[Literal[
        "DAY", "NIGHT", "MORNING", "EVENING", "OVERTIME",
        "ROTATION", "HOLIDAY", "OFF", "WEEKLY_OFF", "LEAVE", "TRAINING", "WFH",
    ]] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    break_duration_minutes: Optional[int] = Field(None, ge=0, le=180)
    work_location: Optional[str] = Field(None, max_length=150)
    notes: Optional[str] = Field(None, max_length=1000)
    override_conflict: bool = False
    override_reason: Optional[str] = Field(None, max_length=500)
    replace_existing: bool = False
    publish_immediately: bool = False
    partial_mode: bool = False

    @model_validator(mode="before")
    @classmethod
    def normalize_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            d = dict(data)
            if "shift_type" in d and isinstance(d["shift_type"], str):
                d["shift_type"] = d["shift_type"].strip().upper().replace(" ", "_").replace("-", "_")
            return d
        return data

    @field_validator("start_time", "end_time")
    @classmethod
    def validate_time(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        try:
            return parse_time_str(v).strftime("%H:%M")
        except InvalidTimeFormatError as exc:
            raise ValueError(str(exc))

    @model_validator(mode="after")
    def validate_bulk_constraints(self) -> "RosterBulkCreateRequest":
        self.employee_ids = list(dict.fromkeys(self.employee_ids))
        has_dates = bool(self.dates)
        has_range = self.start_date is not None and self.end_date is not None
        if not has_dates and not has_range:
            raise ValueError("Either dates[] or start_date+end_date must be provided.")
        if has_dates and has_range:
            raise ValueError("Provide either dates[] or start_date+end_date, not both.")
        if has_range:
            if self.end_date < self.start_date:
                raise ValueError("end_date must be greater than or equal to start_date.")
            date_count = (self.end_date - self.start_date).days + 1
        else:
            date_count = len(set(self.dates or []))
        if len(self.employee_ids) * date_count > 2000:
            raise ValueError("Bulk operation limited to 2000 employee-date entries.")
        is_off = self.shift_type in ("OFF", "WEEKLY_OFF", "HOLIDAY", "LEAVE")
        if is_off:
            self.start_time = None
            self.end_time = None
        else:
            if (self.start_time is None) != (self.end_time is None):
                raise ValueError("start_time and end_time must be provided together or both omitted.")
            if self.start_time and self.end_time:
                if parse_time_str(self.start_time) == parse_time_str(self.end_time):
                    raise ValueError("start_time must be different from end_time.")
                dur = _compute_duration_minutes(self.start_time, self.end_time)
                if dur < 60 or dur > 960:
                    raise ValueError("Roster shift duration must be between 60 minutes and 960 minutes.")
        if self.override_conflict and not (self.override_reason and len(self.override_reason.strip()) >= 5):
            raise ValueError("override_reason (at least 5 chars) is required when override_conflict is true.")
        return self


class RosterPlanCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, max_length=120)
    department: Optional[str] = Field(None, max_length=100)
    plan_type: Literal["WEEKLY", "MONTHLY", "ROTATION", "HOLIDAY", "CUSTOM"] = "MONTHLY"
    period_start: date
    period_end: date
    allow_split_shifts: bool = False

    @model_validator(mode="after")
    def validate_period(self) -> "RosterPlanCreateRequest":
        if self.period_end < self.period_start:
            raise ValueError("period_end must be greater than or equal to period_start.")
        return self


class RosterPlanPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: Optional[int] = Field(None, ge=1)
    auto_approve_pending: bool = Field(
        False,
        description="If true, also mark PENDING entries inside this draft plan as APPROVED during publish.",
    )
    notify_employees: bool = True
    reason: Optional[str] = Field(None, max_length=500)


class RosterPlanArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: Optional[int] = Field(None, ge=1)
    reason: Optional[str] = Field(None, max_length=500)


class RosterEntryDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: Optional[str] = Field(None, max_length=500)
    override_conflict: bool = False
    override_reason: Optional[str] = Field(None, max_length=500)
    expected_version: Optional[int] = Field(None, ge=1)

    @model_validator(mode="after")
    def validate_override(self) -> "RosterEntryDecisionRequest":
        if self.override_conflict and not (self.override_reason and len(self.override_reason.strip()) >= 5):
            raise ValueError("override_reason (at least 5 chars) is required when override_conflict is true.")
        return self


class RosterConflictCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: uuid.UUID
    shift_date: date
    shift_id: Optional[uuid.UUID] = None
    shift_type: Optional[Literal[
        "DAY", "NIGHT", "MORNING", "EVENING", "OVERTIME",
        "ROTATION", "HOLIDAY", "OFF", "WEEKLY_OFF", "LEAVE", "TRAINING", "WFH",
    ]] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    exclude_entry_id: Optional[uuid.UUID] = None

    @field_validator("start_time", "end_time")
    @classmethod
    def validate_time(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        try:
            return parse_time_str(v).strftime("%H:%M")
        except InvalidTimeFormatError as exc:
            raise ValueError(str(exc))


class RosterEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    plan_id: Optional[uuid.UUID] = None
    employee_id: uuid.UUID
    employee_name: str
    department: str
    designation: str
    date: date
    shift: str
    shift_id: Optional[uuid.UUID] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    working_hours: Optional[float] = None
    break_time: Optional[float] = None
    location: Optional[str] = None
    manager: Optional[str] = None
    status: str
    plan_status: Optional[str] = None
    version: int = 1
    is_override: bool = False
    override_reason: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class RosterListResponse(BaseModel):
    items: List[RosterEntryResponse]
    total: int
    page: int
    limit: int


# ─────────────────────────────────────────────────────────────────────────────
# Self Schedule Schema
# ─────────────────────────────────────────────────────────────────────────────


class ScheduleShiftInfo(BaseModel):
    id: Optional[uuid.UUID] = None
    name: str
    code: Optional[str] = None
    start_time: str
    end_time: str
    is_overnight: bool
    source: Literal["roster", "assignment", "company_shifts", "company_default", "fallback", "historical_attendance"]


class ScheduleToday(BaseModel):
    date: date
    day: str
    shift_name: str
    start_time: str
    end_time: str
    is_overnight: bool
    is_off: bool
    is_holiday: bool
    holiday_name: Optional[str] = None
    source: Literal["roster", "assignment", "company_shifts", "company_default", "fallback", "historical_attendance"]
    checked_in: bool
    checked_out: bool
    check_in_time: Optional[datetime] = None
    check_out_time: Optional[datetime] = None
    working_hours: Optional[float] = None
    is_late: bool
    late_minutes: int


class ScheduleUpcoming(BaseModel):
    date: date
    day: str
    shift_name: str
    start_time: str
    end_time: str
    is_overnight: bool
    is_off: bool
    is_holiday: bool
    holiday_name: Optional[str] = None
    source: Literal["roster", "assignment", "company_shifts", "company_default", "fallback", "historical_attendance"]
    working_hours: float


class ScheduleHistory(BaseModel):
    attendance_id: Optional[uuid.UUID] = None
    date: date
    day: str
    shift_name: str
    scheduled_start: Optional[str] = None
    scheduled_end: Optional[str] = None
    check_in_time: Optional[datetime] = None
    check_out_time: Optional[datetime] = None
    working_hours: Optional[float] = None
    overtime_hours: float = 0.0
    status: Literal["Present", "Late", "Half Day", "Absent", "On Leave", "Off", "Holiday", "Auto Closed"]
    is_late: bool
    late_minutes: int
    is_early_checkout: bool
    early_minutes: int
    auto_closed: bool


class SelfScheduleResponse(BaseModel):
    has_assigned_shift: bool
    timezone: str
    employee: Dict[str, Any]
    current_shift: Optional[ScheduleShiftInfo] = None
    today: Optional[ScheduleToday] = None
    upcoming: List[ScheduleUpcoming] = []
    history: List[ScheduleHistory] = []
