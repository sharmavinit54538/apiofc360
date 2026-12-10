"""Schemas for Face Attendance biometric enrollment, check-in, check-out, and geofence verification."""

from __future__ import annotations

import math
import uuid
from datetime import datetime
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator


class FaceStatusResponse(BaseModel):
    """Response containing face enrollment status."""
    is_enrolled: bool
    is_face_enrolled: bool = False
    enrolled_at: Optional[str] = None
    can_re_enroll: bool = False


class FaceChallengeRequest(BaseModel):
    """Request payload to mint a single-use live verification challenge."""
    operation: str = Field(
        ...,
        description="Operation binding: FACE_ENROLL, FACE_CHECK_IN, FACE_CHECK_OUT, BREAK_START, or BREAK_END",
    )


class FaceChallengeResponse(BaseModel):
    """Server-issued single-use verification challenge."""
    challenge_token: str
    challenge_id: str
    operation: str
    expires_at: str
    expires_in_seconds: int


class FaceEnrollRequest(BaseModel):
    """Request payload for enrolling an employee's face embedding."""
    image_base64: str = Field(..., description="Base64 encoded face image")
    allow_re_enroll: bool = Field(
        False, description="Allow overwriting an existing face enrollment when true"
    )
    challenge_token: Optional[str] = Field(
        None, description="Server-issued single-use live verification challenge token"
    )
    idempotency_key: Optional[str] = Field(
        None, description="Client idempotency key for safe retries"
    )


class FaceResetResponse(BaseModel):
    """Response after HR-authorized biometric reset or re-enroll unlock."""
    employee_id: str
    action: str
    message: str


class FaceEnrollResponse(BaseModel):
    """Response after enrolling face biometric embedding."""
    is_enrolled: bool = True
    action: str = "enrolled"
    message: str = "Face enrolled successfully"


class CheckInRequest(BaseModel):
    """Request payload for AI facial recognition check-in."""
    image_base64: str = Field(..., description="Captured live face image base64")
    location: Optional[dict[str, Any]] = Field(None, description="GPS location details e.g. latitude, longitude, accuracy")
    notes: Optional[str] = Field(None, description="Optional notes for check-in")
    device_info: Optional[str] = Field(None, description="Device and browser info")
    ip_address: Optional[str] = Field(None, description="Client IP address")
    work_mode: Optional[str] = Field(None, description="Work mode: office, remote, field")
    challenge_token: Optional[str] = Field(None, description="Server-issued single-use verification challenge token")
    idempotency_key: Optional[str] = Field(None, description="Optional client idempotency key")


class CheckOutRequest(BaseModel):
    """Request payload for AI facial recognition check-out."""
    image_base64: str = Field(..., description="Captured live face image base64")
    location: Optional[dict[str, Any]] = Field(None, description="GPS location details e.g. latitude, longitude, accuracy")
    notes: Optional[str] = Field(None, description="Optional notes for check-out")
    device_info: Optional[str] = Field(None, description="Device and browser info")
    ip_address: Optional[str] = Field(None, description="Client IP address")
    work_mode: Optional[str] = Field(None, description="Work mode: office, remote, field")
    challenge_token: Optional[str] = Field(None, description="Server-issued single-use verification challenge token")
    idempotency_key: Optional[str] = Field(None, description="Optional client idempotency key")


class GeofenceVerifyRequest(BaseModel):
    """Request payload for GPS geofence verification."""
    latitude: Optional[float] = Field(None, description="Employee GPS latitude")
    longitude: Optional[float] = Field(None, description="Employee GPS longitude")
    accuracy: Optional[float] = Field(None, description="GPS accuracy radius in meters")
    work_mode: Optional[str] = Field(None, description="Work mode: office, remote, field")

    @field_validator("latitude", "longitude", "accuracy", mode="before")
    @classmethod
    def _reject_bool_or_non_finite(cls, v: Any) -> Optional[float]:
        if v is None:
            return None
        if isinstance(v, bool):
            raise ValueError("Coordinate/accuracy values cannot be booleans.")
        try:
            num = float(v)
        except (TypeError, ValueError) as exc:
            raise ValueError("Coordinate/accuracy values must be valid numbers.") from exc
        if not math.isfinite(num):
            raise ValueError("Coordinate/accuracy values must be finite.")
        return num


class GeofenceVerifyResponse(BaseModel):
    """Response from geofence verification."""
    inside_geofence: bool
    distance: Optional[float] = None
    allowed_radius: float = 200.0
    accuracy: Optional[float] = None
    status: str
    office_name: str
    message: str


class BreakStartRequest(BaseModel):
    """Request payload to start a break session."""
    image_base64: Optional[str] = Field(None, description="Captured live face image base64")
    location: Optional[dict[str, Any]] = Field(None, description="GPS location details e.g. latitude, longitude, accuracy")
    notes: Optional[str] = Field(None, description="Optional reason or notes for the break")
    device_info: Optional[str] = Field(None, description="Device and browser info")
    ip_address: Optional[str] = Field(None, description="Client IP address")
    work_mode: Optional[str] = Field(None, description="Work mode: office, remote, field")
    challenge_token: Optional[str] = Field(None, description="Server-issued single-use verification challenge token")
    idempotency_key: Optional[str] = Field(None, description="Optional client idempotency key")


class BreakEndRequest(BaseModel):
    """Request payload to end a break session."""
    image_base64: Optional[str] = Field(None, description="Captured live face image base64")
    location: Optional[dict[str, Any]] = Field(None, description="GPS location details e.g. latitude, longitude, accuracy")
    notes: Optional[str] = Field(None, description="Optional notes for ending the break")
    device_info: Optional[str] = Field(None, description="Device and browser info")
    ip_address: Optional[str] = Field(None, description="Client IP address")
    work_mode: Optional[str] = Field(None, description="Work mode: office, remote, field")
    challenge_token: Optional[str] = Field(None, description="Server-issued single-use verification challenge token")
    idempotency_key: Optional[str] = Field(None, description="Optional client idempotency key")


class BreakSessionResponse(BaseModel):
    """Break session response item."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    attendance_id: uuid.UUID
    break_start: datetime
    break_end: Optional[datetime] = None
    duration_minutes: Optional[float] = None
    status: str
    notes: Optional[str] = None
    start_image_url: Optional[str] = None
    end_image_url: Optional[str] = None
    start_face_distance: Optional[float] = None
    end_face_distance: Optional[float] = None
    start_liveness_score: Optional[float] = None
    end_liveness_score: Optional[float] = None
    start_latitude: Optional[float] = None
    start_longitude: Optional[float] = None
    end_latitude: Optional[float] = None
    end_longitude: Optional[float] = None
    face_distance: Optional[float] = None
    liveness_score: Optional[float] = None
    image_url: Optional[str] = None

