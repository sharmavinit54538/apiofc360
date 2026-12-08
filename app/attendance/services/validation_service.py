"""Validation service for Face Attendance business rules, biometric matching, and file uploads."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import List, Optional, Union

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import and_, select
from zoneinfo import ZoneInfo

from app.attendance.repositories.attendance_repository import AttendanceRepository
from app.attendance.services.face_service import FaceRecognitionService, MATCH_DISTANCE_THRESHOLD
from app.attendance.utils.biometric_crypto import (
    BiometricDecryptionError,
    BiometricEncryptionError,
    decrypt_face_embedding,
)
from app.attendance.utils.session_expiry import compute_session_expiry_utc, resolve_auto_close_policy
from app.models.exit import EmployeeExit
from app.models.employee import Employee
from app.attendance.utils.timezone import now_utc

# Validation Constants
ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB limit
MAX_SHIFT_HOURS = 16  # Maximum shift duration before considering session stale


class ActiveSessionInfo:
    """Info about an active session for frontend sync."""
    def __init__(self, session_id: str, check_in_time: str, status: str, date: str, shift_name: str | None = None, is_late: bool = False):
        self.session_id = session_id
        self.check_in_time = check_in_time
        self.status = status
        self.date = date
        self.shift_name = shift_name
        self.is_late = is_late

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "check_in_time": self.check_in_time,
            "status": self.status,
            "date": self.date,
            "shift_name": self.shift_name,
            "is_late": self.is_late,
        }


class AttendanceValidationService:
    """Validates daily Face Attendance business rules, biometrics, and uploads."""

    def __init__(self, repo: AttendanceRepository) -> None:
        self.repo = repo

    def validate_image(self, file: UploadFile) -> None:
        """Validates file suffix and file size <= 10MB."""
        filename = file.filename or ""
        ext = filename.split(".")[-1].lower() if "." in filename else ""
        if ext not in ALLOWED_EXTENSIONS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "FACE_QUALITY_LOW",
                    "message": f"Invalid file format '.{ext}'. Allowed types: {', '.join(ALLOWED_EXTENSIONS)}",
                },
            )

        file.file.seek(0, 2)
        size = file.file.tell()
        file.file.seek(0)
        if size > MAX_FILE_SIZE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "FACE_QUALITY_LOW",
                    "message": f"File is too large ({size / (1024*1024):.2f}MB). Maximum allowed is 10MB.",
                },
            )

    def validate_employee(
        self,
        employee: Employee | None,
        company_id: uuid.UUID,
        business_date: Optional[date] = None,
        allow_checkout_open_session: bool = False,
    ) -> Employee:
        """Asserts employee profile exists, is active/joined, and matches company scope."""
        if not employee:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "EMPLOYEE_NOT_FOUND", "message": "Employee record not found for this user account."},
            )
        if employee.company_id != company_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "TENANT_MISMATCH", "message": "Employee company context mismatch."},
            )
        if getattr(employee, "is_deleted", False):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "EMPLOYEE_INACTIVE", "message": "Employee account is inactive or deactivated."},
            )
        if not allow_checkout_open_session:
            if not getattr(employee, "is_active", True) or getattr(employee, "deactivated_at", None) is not None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "EMPLOYEE_INACTIVE", "message": "Employee account is inactive or deactivated."},
                )
            norm_status = str(getattr(employee, "status", "") or "").strip().upper()
            norm_emp_status = str(getattr(employee, "employment_status", "") or "").strip().upper()
            blocked_statuses = {
                "INACTIVE",
                "TERMINATED",
                "EXITED",
                "SUSPENDED",
                "ABSCONDED",
                "DEACTIVATED",
                "RELIEVED",
            }
            if norm_status in blocked_statuses or norm_emp_status in blocked_statuses:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "EMPLOYEE_INACTIVE", "message": "Employee employment status is not eligible for attendance."},
                )
            joining_date = getattr(employee, "joining_date", None)
            if business_date is not None and joining_date is not None and business_date < joining_date:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "EMPLOYMENT_NOT_STARTED",
                        "message": f"Attendance cannot be marked before joining date ({joining_date.isoformat()}).",
                    },
                )
        return employee

    async def validate_employment_eligibility(
        self,
        employee: Employee | None,
        company_id: uuid.UUID,
        business_date: date,
        allow_checkout_open_session: bool = False,
    ) -> Employee:
        """Full employment eligibility validation including exit / LWD enforcement."""
        emp = self.validate_employee(
            employee,
            company_id,
            business_date=business_date,
            allow_checkout_open_session=allow_checkout_open_session,
        )
        if allow_checkout_open_session:
            return emp

        exit_stmt = (
            select(EmployeeExit)
            .where(
                and_(
                    EmployeeExit.employee_id == emp.id,
                    EmployeeExit.company_id == company_id,
                    EmployeeExit.is_deleted == False,
                )
            )
            .order_by(EmployeeExit.created_at.desc())
        )
        exit_rec = (await self.repo.db.execute(exit_stmt)).scalars().first()
        if exit_rec is not None:
            exit_status = str(getattr(exit_rec, "status", "") or "").strip().upper()
            if exit_status not in {
                "CANCELLED",
                "WITHDRAWN",
                "REVOKED",
                "REJECTED",
                "HR_REJECTED",
                "MANAGER_REJECTED",
            }:
                if exit_status in {"COMPLETED", "CLOSED", "RELIEVED", "EXITED", "TERMINATED"}:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={
                            "code": "EMPLOYEE_EXITED",
                            "message": "Employee separation/exit has been finalized.",
                        },
                    )
                effective_lwd = getattr(exit_rec, "last_working_date", None) or getattr(
                    exit_rec, "effective_date", None
                )
                if effective_lwd is not None and business_date > effective_lwd:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={
                            "code": "EMPLOYEE_EXITED",
                            "message": f"Attendance is closed after last working date ({effective_lwd.isoformat()}).",
                        },
                    )
        return emp

    async def assert_no_active_session_or_auto_close(
        self,
        employee_id: uuid.UUID,
        company_tz: ZoneInfo,
        max_shift_hours: Optional[int] = None,
        company_id: Optional[uuid.UUID] = None,
        company_settings: Optional[dict] = None,
    ) -> Optional[ActiveSessionInfo]:
        """Check for active session. Only auto-close after resolved shift end + grace.

        Preserves active overnight sessions across local midnight until shift expiry.
        """
        active_session = await self.repo.get_active_session(employee_id, company_id=company_id)
        if not active_session:
            return None

        policy = resolve_auto_close_policy(company_settings)
        if not active_session.check_in_time:
            if policy["enabled"]:
                await self.repo.auto_close_stale_session(
                    employee_id,
                    company_tz,
                    max_shift_hours=max_shift_hours,
                    company_id=company_id,
                    company_settings=company_settings,
                )
                return None
            return None

        effective_max_hours = (
            max_shift_hours if max_shift_hours is not None else policy["max_shift_hours"]
        )
        expiry_utc = compute_session_expiry_utc(
            check_in_time=active_session.check_in_time,
            scheduled_end=active_session.scheduled_end,
            company_tz=company_tz,
            max_shift_hours=effective_max_hours,
            post_shift_grace_hours=policy["post_shift_grace_hours"],
        )

        if policy["enabled"] and now_utc() > expiry_utc:
            await self.repo.auto_close_stale_session(
                employee_id,
                company_tz,
                max_shift_hours=max_shift_hours,
                company_id=company_id,
                company_settings=company_settings,
            )
            return None

        return ActiveSessionInfo(
            session_id=str(active_session.id),
            check_in_time=active_session.check_in_time.isoformat(),
            status=active_session.status,
            date=active_session.date.isoformat() if active_session.date else "",
            shift_name=active_session.shift_name,
            is_late=bool(active_session.is_late),
        )

    async def assert_no_duplicate_checkin(self, employee_id: uuid.UUID, dt: date) -> None:
        """Asserts no check-in record exists on date (One attendance per day rule)."""
        record = await self.repo.get_record_by_date(employee_id, dt)
        if record:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "ALREADY_CHECKED_IN",
                    "message": f"Employee has already checked in on {dt.isoformat()}. Only one attendance per day is allowed.",
                },
            )

    def validate_face_enrolled(self, employee: Employee) -> List[float]:
        """Enforces mandatory face enrollment guard and returns decrypted enrolled embedding.

        Fails closed with HTTP 503 if encryption keys or ciphertext cannot be verified
        rather than misreporting decryption failure as FACE_NOT_ENROLLED.
        """
        raw_embedding = getattr(employee, "face_embedding", None)
        is_enrolled = getattr(employee, "is_face_enrolled", False)

        if not is_enrolled or not raw_embedding:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "FACE_NOT_ENROLLED",
                    "message": "Face not enrolled. Please complete face registration first.",
                },
            )

        try:
            decrypted = decrypt_face_embedding(raw_embedding)
        except (BiometricEncryptionError, BiometricDecryptionError) as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "BIOMETRIC_DECRYPTION_FAILED",
                    "message": str(exc) or "Enrolled biometric template cannot be decrypted with current key configuration.",
                },
            )

        if not decrypted:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "BIOMETRIC_DECRYPTION_FAILED",
                    "message": "Enrolled biometric template is empty or corrupted.",
                },
            )
        return decrypted

    def validate_face_match(
        self,
        employee: Employee,
        live_embedding: List[float],
        threshold: float = MATCH_DISTANCE_THRESHOLD,
    ) -> float:
        """Validates that live face embedding matches registered profile embedding.
        
        Raises HTTPException 400 with FACE_MISMATCH if distance > threshold.
        """
        saved_embedding = self.validate_face_enrolled(employee)

        is_match, distance = FaceRecognitionService.compare_embeddings(
            saved_embedding=saved_embedding,
            live_embedding=live_embedding,
            threshold=threshold,
        )

        if not is_match:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "FACE_MISMATCH",
                    "message": f"Face verification failed (distance {distance:.3f} > threshold {threshold:.2f}). Face does not match registered profile.",
                },
            )

        return distance


# ---------------------------------------------------------------------------
# Payroll attendance cut-off guards (Step 3)
# ---------------------------------------------------------------------------

RETROACTIVE_ATTENDANCE_ROLES = frozenset({"org_owner", "admin", "company_admin", "hr_admin", "cfo", "ceo"})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def get_payroll_period_for_attendance_date(
    session,
    company_id: uuid.UUID | None,
    attendance_date: date,
):
    """Resolve the canonical period for an attendance/leave date.

    ``PayrollPeriod`` is authoritative.  The legacy ``PayCycle`` lookup is a
    fallback for tenants that have not yet opened a canonical period.
    """
    from sqlalchemy import select
    from app.models.payroll_models import PayrollPeriod

    stmt = select(PayrollPeriod).where(
        PayrollPeriod.start_date <= attendance_date,
        PayrollPeriod.end_date >= attendance_date,
    )
    if company_id is not None:
        stmt = stmt.where(PayrollPeriod.company_id == company_id)
    stmt = stmt.order_by(PayrollPeriod.period_year.desc(), PayrollPeriod.period_month.desc()).limit(1).with_for_update().execution_options(populate_existing=True)
    period = (await session.execute(stmt)).scalars().first()
    if period is not None:
        return period

    from app.models.payroll import PayCycle

    legacy_stmt = select(PayCycle).where(
        PayCycle.period_month == attendance_date.month,
        PayCycle.period_year == attendance_date.year,
    )
    if company_id is not None:
        legacy_stmt = legacy_stmt.where(PayCycle.company_id == company_id)
    if hasattr(PayCycle, "start_date"):
        legacy_stmt = legacy_stmt.where(
            (PayCycle.start_date.is_(None)) | (PayCycle.start_date <= attendance_date),
            (PayCycle.end_date.is_(None)) | (PayCycle.end_date >= attendance_date),
        )
    legacy_stmt = legacy_stmt.order_by(PayCycle.created_at.desc()).limit(1).with_for_update().execution_options(populate_existing=True)
    return (await session.execute(legacy_stmt)).scalars().first()


def attendance_period_block_reason(period, at: datetime | None = None) -> str | None:
    """Return a stable reason code when a period is closed for corrections."""
    if period is None:
        return None
    if getattr(period, "attendance_locked_at", None) is not None:
        return "ATTENDANCE_PERIOD_LOCKED"
    # Older rows only have the general payroll lock.  Treat terminal states as
    # locked too, but do not let an ordinary OPEN period block attendance.
    if bool(getattr(period, "is_locked", False)) or str(getattr(period, "status", "")).upper() in {
        "LOCKED", "CLOSED", "PAID", "FINALIZED"
    }:
        return "ATTENDANCE_PERIOD_LOCKED"
    deadline = _as_utc(getattr(period, "regularisation_deadline", None))
    if deadline is not None and _as_utc(at or _utc_now()) > deadline:
        return "REGULARISATION_DEADLINE_PASSED"
    return None


async def assert_attendance_period_editable(
    session,
    company_id: uuid.UUID | None,
    attendance_date: date,
    *,
    action: str = "attendance regularisation",
    allow_retroactive: bool = False,
    actor_role: str | None = None,
    at: datetime | None = None,
):
    """Block attendance/leave changes after cut-off or attendance lock.

    Authorized HR/finance reviewers may explicitly use ``allow_retroactive``;
    callers must then create an :class:`ArrearLedger` entry.  The function
    returns the resolved period so callers can record its ID in that entry.
    """
    period = await get_payroll_period_for_attendance_date(session, company_id, attendance_date)
    reason = attendance_period_block_reason(period, at=at)
    if reason is None:
        return period
    if allow_retroactive and (actor_role or "").lower() in RETROACTIVE_ATTENDANCE_ROLES:
        return period
    message = (
        f"Cannot {action}: attendance is locked for this payroll period."
        if reason == "ATTENDANCE_PERIOD_LOCKED"
        else f"Cannot {action}: the regularisation deadline has passed."
    )
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": reason, "message": message, "period_id": str(period.id)},
    )


# Short aliases used by older attendance integrations.
assert_regularisation_allowed = assert_attendance_period_editable
validate_payroll_attendance_lock = assert_attendance_period_editable
