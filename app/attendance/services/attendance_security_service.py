"""Single-use face verification challenges and durable PG idempotency."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import secrets
from typing import Any, Optional, Tuple
import uuid

from fastapi import HTTPException
from sqlalchemy import and_, delete, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.models.attendance_security import (
    AttendanceIdempotencyRecord,
    AttendanceVerificationChallenge,
)
from app.core.config import settings

logger = logging.getLogger(__name__)
UTC = timezone.utc

VALID_CHALLENGE_OPERATIONS = frozenset({
    "FACE_ENROLL",
    "FACE_CHECK_IN",
    "FACE_CHECK_OUT",
    "BREAK_START",
    "BREAK_END",
})


def compute_canonical_request_hash(payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 fingerprint for idempotency checks."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def hash_image_fingerprint(image_base64: str) -> str:
    """Hash raw base64 payload without storing raw images in idempotency records."""
    return hashlib.sha256((image_base64 or "").encode("utf-8")).hexdigest()


def normalize_idempotency_key(raw_key: Optional[str]) -> Optional[str]:
    """Validate optional client idempotency key length and non-blank value."""
    if raw_key is None:
        return None
    if not isinstance(raw_key, str):
        raise HTTPException(
            status_code=422,
            detail={
                "error": "INVALID_IDEMPOTENCY_KEY",
                "message": "Idempotency key must be a non-empty string.",
            },
        )
    stripped = raw_key.strip()
    if not stripped:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "INVALID_IDEMPOTENCY_KEY",
                "message": "Idempotency key cannot be blank.",
            },
        )
    if len(stripped) > 128:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "INVALID_IDEMPOTENCY_KEY",
                "message": "Idempotency key exceeds maximum length of 128 characters.",
            },
        )
    return stripped


class AttendanceSecurityService:
    """Coordinates atomic single-use challenges and durable PG idempotency."""

    def __init__(self, db: AsyncSession):
        self.db = db

    def _is_postgresql(self) -> bool:
        try:
            bind = self.db.get_bind()
            return bool(bind is not None and bind.dialect.name == "postgresql")
        except Exception:
            return False

    async def issue_challenge(
        self,
        *,
        company_id: uuid.UUID,
        user_id: uuid.UUID,
        employee_id: uuid.UUID,
        operation: str,
        ttl_seconds: Optional[int] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> dict[str, Any]:
        """Issue a fresh server-signed single-use challenge scoped to employee+operation."""
        op = (operation or "").strip().upper()
        if op not in VALID_CHALLENGE_OPERATIONS:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "INVALID_CHALLENGE_OPERATION",
                    "message": f"Unsupported challenge operation '{operation}'.",
                },
            )

        ttl = max(
            15,
            min(int(ttl_seconds or settings.FACE_CHALLENGE_TTL_SECONDS), 300),
        )
        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=ttl)
        raw_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        nonce = secrets.token_hex(16)

        record = AttendanceVerificationChallenge(
            id=uuid.uuid4(),
            company_id=company_id,
            user_id=user_id,
            employee_id=employee_id,
            operation=op,
            token_hash=token_hash,
            nonce=nonce,
            expires_at=expires_at,
            consumed_at=None,
            request_ip=(ip_address or "")[:45] or None,
            user_agent=(user_agent or "")[:255] or None,
        )
        self.db.add(record)
        await self.db.flush()
        await self.db.commit()

        return {
            "challenge_token": raw_token,
            "challenge_id": str(record.id),
            "nonce": nonce,
            "operation": op,
            "expires_at": expires_at.isoformat(),
            "expires_in_seconds": ttl,
        }

    async def consume_challenge(
        self,
        *,
        challenge_token: Optional[str],
        company_id: uuid.UUID,
        user_id: uuid.UUID,
        employee_id: uuid.UUID,
        operation: str,
        attendance_id: Optional[uuid.UUID] = None,
    ) -> uuid.UUID:
        """Atomically consume a server-issued single-use verification challenge."""
        op = (operation or "").strip().upper()
        if op not in VALID_CHALLENGE_OPERATIONS:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "INVALID_CHALLENGE_OPERATION",
                    "message": f"Unsupported challenge operation '{operation}'.",
                },
            )

        if not challenge_token or not isinstance(challenge_token, str) or not challenge_token.strip():
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "CHALLENGE_REQUIRED",
                    "message": "A live face verification challenge token is required.",
                },
            )

        token_hash = hashlib.sha256(challenge_token.strip().encode("utf-8")).hexdigest()
        now = datetime.now(UTC)

        stmt = (
            update(AttendanceVerificationChallenge)
            .where(
                and_(
                    AttendanceVerificationChallenge.token_hash == token_hash,
                    AttendanceVerificationChallenge.company_id == company_id,
                    AttendanceVerificationChallenge.user_id == user_id,
                    AttendanceVerificationChallenge.employee_id == employee_id,
                    AttendanceVerificationChallenge.operation == op,
                    AttendanceVerificationChallenge.consumed_at.is_(None),
                    AttendanceVerificationChallenge.expires_at > now,
                )
            )
            .values(consumed_at=now, attendance_id=attendance_id)
            .returning(AttendanceVerificationChallenge.id)
        )
        res = await self.db.execute(stmt)
        consumed_id = res.scalar_one_or_none()
        if consumed_id is not None:
            return consumed_id

        # Inspect why atomic consumption failed so caller gets accurate fail-closed status.
        existing_res = await self.db.execute(
            select(AttendanceVerificationChallenge).where(
                AttendanceVerificationChallenge.token_hash == token_hash
            )
        )
        existing = existing_res.scalar_one_or_none()
        if existing is None:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "CHALLENGE_INVALID",
                    "message": "Invalid face verification challenge token.",
                },
            )
        if existing.consumed_at is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "CHALLENGE_ALREADY_USED",
                    "message": "This face verification challenge has already been used. Please request a new challenge.",
                },
            )
        if (
            existing.company_id != company_id
            or existing.user_id != user_id
            or existing.employee_id != employee_id
            or existing.operation != op
        ):
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "CHALLENGE_SCOPE_MISMATCH",
                    "message": "Face verification challenge does not match this user or operation.",
                },
            )
        if existing.expires_at <= now:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "CHALLENGE_EXPIRED",
                    "message": "Face verification challenge expired. Please retry verification.",
                },
            )
        raise HTTPException(
            status_code=400,
            detail={
                "error": "CHALLENGE_INVALID",
                "message": "Unable to consume face verification challenge.",
            },
        )

    async def burn_consumed_challenge_after_rollback(self, challenge_id: Optional[uuid.UUID]) -> None:
        """Persist single-use consumption of a challenge even when business validation fails."""
        if challenge_id is None:
            return
        try:
            now = datetime.now(UTC)
            await self.db.execute(
                update(AttendanceVerificationChallenge)
                .where(
                    and_(
                        AttendanceVerificationChallenge.id == challenge_id,
                        AttendanceVerificationChallenge.consumed_at.is_(None),
                    )
                )
                .values(consumed_at=now)
            )
            await self.db.commit()
        except Exception as exc:
            logger.warning("Failed to persist burned challenge %s after failure: %s", challenge_id, exc)
            try:
                await self.db.rollback()
            except Exception:
                pass

    async def attach_challenge_attendance(
        self,
        challenge_id: Optional[uuid.UUID],
        attendance_id: uuid.UUID,
    ) -> None:
        if challenge_id is None:
            return
        await self.db.execute(
            update(AttendanceVerificationChallenge)
            .where(AttendanceVerificationChallenge.id == challenge_id)
            .values(attendance_id=attendance_id)
        )

    async def claim_idempotency(
        self,
        *,
        company_id: uuid.UUID,
        employee_id: uuid.UUID,
        operation: str,
        idempotency_key: Optional[str],
        request_hash: str,
    ) -> Tuple[Optional[uuid.UUID], Optional[Tuple[int, dict[str, Any]]]]:
        """Claim an idempotency key transactionally or replay an identical completed response.

        Returns ``(claim_record_id, None)`` when the caller owns execution, or
        ``(None, (status_code, response_body))`` when replaying a committed response.
        When ``idempotency_key`` is ``None``, returns ``(None, None)``.
        """
        norm_key = normalize_idempotency_key(idempotency_key)
        if norm_key is None:
            return None, None

        op = (operation or "").strip().upper()
        now = datetime.now(UTC)
        ttl_hours = max(1, int(settings.ATTENDANCE_IDEMPOTENCY_TTL_HOURS))
        expires_at = now + timedelta(hours=ttl_hours)
        new_id = uuid.uuid4()

        if self._is_postgresql():
            # Clean up expired entry if present so same key can cleanly re-execute after TTL.
            await self.db.execute(
                delete(AttendanceIdempotencyRecord).where(
                    and_(
                        AttendanceIdempotencyRecord.company_id == company_id,
                        AttendanceIdempotencyRecord.employee_id == employee_id,
                        AttendanceIdempotencyRecord.operation == op,
                        AttendanceIdempotencyRecord.idempotency_key == norm_key,
                        AttendanceIdempotencyRecord.expires_at <= now,
                    )
                )
            )
            ins = (
                pg_insert(AttendanceIdempotencyRecord)
                .values(
                    id=new_id,
                    company_id=company_id,
                    employee_id=employee_id,
                    operation=op,
                    idempotency_key=norm_key,
                    request_hash=request_hash,
                    status="IN_PROGRESS",
                    expires_at=expires_at,
                )
                .on_conflict_do_nothing(
                    index_elements=["company_id", "employee_id", "operation", "idempotency_key"]
                )
                .returning(AttendanceIdempotencyRecord.id)
            )
            res = await self.db.execute(ins)
            inserted_id = res.scalar_one_or_none()
            if inserted_id is not None:
                return inserted_id, None
        else:
            existing_pre = (
                await self.db.execute(
                    select(AttendanceIdempotencyRecord).where(
                        and_(
                            AttendanceIdempotencyRecord.company_id == company_id,
                            AttendanceIdempotencyRecord.employee_id == employee_id,
                            AttendanceIdempotencyRecord.operation == op,
                            AttendanceIdempotencyRecord.idempotency_key == norm_key,
                        )
                    )
                )
            ).scalar_one_or_none()
            if existing_pre is None or existing_pre.expires_at <= now:
                if existing_pre is not None:
                    await self.db.delete(existing_pre)
                    await self.db.flush()
                rec = AttendanceIdempotencyRecord(
                    id=new_id,
                    company_id=company_id,
                    employee_id=employee_id,
                    operation=op,
                    idempotency_key=norm_key,
                    request_hash=request_hash,
                    status="IN_PROGRESS",
                    expires_at=expires_at,
                )
                self.db.add(rec)
                await self.db.flush()
                return new_id, None

        # Existing active record found — inspect payload hash and completion status.
        existing = (
            await self.db.execute(
                select(AttendanceIdempotencyRecord)
                .where(
                    and_(
                        AttendanceIdempotencyRecord.company_id == company_id,
                        AttendanceIdempotencyRecord.employee_id == employee_id,
                        AttendanceIdempotencyRecord.operation == op,
                        AttendanceIdempotencyRecord.idempotency_key == norm_key,
                    )
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()

        if existing is None:
            # Rare race where expired record was deleted concurrently; insert cleanly.
            rec = AttendanceIdempotencyRecord(
                id=new_id,
                company_id=company_id,
                employee_id=employee_id,
                operation=op,
                idempotency_key=norm_key,
                request_hash=request_hash,
                status="IN_PROGRESS",
                expires_at=expires_at,
            )
            self.db.add(rec)
            await self.db.flush()
            return new_id, None

        if existing.request_hash != request_hash:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "IDEMPOTENCY_CONFLICT",
                    "message": "This Idempotency-Key has already been used with a different request payload.",
                },
            )

        if existing.status == "COMPLETED" and existing.response_json is not None:
            replayed_body = dict(existing.response_json)
            replayed_body["idempotent_replay"] = True
            if isinstance(replayed_body.get("data"), dict):
                replayed_data = dict(replayed_body["data"])
                replayed_data["idempotent_replay"] = True
                replayed_body["data"] = replayed_data
            return None, (int(existing.status_code or 200), replayed_body)

        raise HTTPException(
            status_code=409,
            detail={
                "error": "IDEMPOTENCY_IN_PROGRESS",
                "message": "An identical request with this Idempotency-Key is currently being processed.",
            },
        )

    async def complete_idempotency(
        self,
        claim_id: Optional[uuid.UUID],
        *,
        status_code: int,
        response_body: dict[str, Any],
        attendance_id: Optional[uuid.UUID] = None,
    ) -> None:
        """Mark claimed idempotency record COMPLETED inside caller's committing transaction."""
        if claim_id is None:
            return
        values: dict[str, Any] = {
            "status": "COMPLETED",
            "status_code": int(status_code),
            "response_json": response_body,
        }
        if attendance_id is not None:
            values["attendance_id"] = attendance_id
        await self.db.execute(
            update(AttendanceIdempotencyRecord)
            .where(AttendanceIdempotencyRecord.id == claim_id)
            .values(**values)
        )
