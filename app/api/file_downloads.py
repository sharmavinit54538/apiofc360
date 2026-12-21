"""Authenticated file download endpoints for private uploads.

These endpoints replace public StaticFiles mounts for sensitive directories
(onboarding, connect, qrcodes, face_attendance) with authenticated,
tenant-scoped downloads that validate path traversal and record ownership.
"""

import hashlib
import os
import uuid
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import FileResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.redis_client import redis_client
from app.db.database import get_db_session
from app.middleware.auth import _check_user_active_cached, get_current_user_claims
from app.models.connect import ConnectSharedFile
from app.models.company import Company
from app.services.company_branding_storage import branding_file, branding_reference
from app.utils.jwt import decode_token

router = APIRouter(prefix="/api/v1/files", tags=["Authenticated File Downloads"])


def _safe_join(base_dir: str, requested_path: str) -> Path | None:
    """Safely resolve a requested path within a base directory, preventing path traversal.

    Returns resolved Path if safe, None if path traversal detected.
    """
    try:
        base = Path(base_dir).resolve()
        requested = (base / requested_path).resolve()
        # Ensure requested path is within base directory
        if not requested.is_relative_to(base):
            return None
        return requested
    except Exception:
        return None


def _get_company_id_from_claims(claims: dict) -> uuid.UUID | None:
    co_id_str = claims.get("company_id")
    if not co_id_str:
        return None
    try:
        return uuid.UUID(str(co_id_str))
    except ValueError:
        return None


def _branding_signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.SECRET_KEY.get_secret_value(), salt="company-branding-media-v1")


def create_branding_signature(*, company_id: uuid.UUID, kind: str, user_id: uuid.UUID | None = None) -> str:
    """Create a short-lived tenant-bound signature for <img>/<link> branding loads."""
    return _branding_signer().dumps({
        "company_id": str(company_id),
        "kind": kind,
        "user_id": str(user_id) if user_id else None,
    })


def _detect_image_media_type(path: Path) -> str:
    """Determine accurate Content-Type from magic bytes with extension fallback."""
    try:
        header = path.read_bytes()[:16]
    except OSError:
        header = b""
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    suffix = path.suffix.lower()
    if suffix == ".png":
        return "image/png"
    if suffix == ".webp":
        return "image/webp"
    return "image/jpeg"


async def _resolve_branding_claims(
    *,
    kind: str,
    request: Request,
    session: AsyncSession,
    sig: str | None = None,
) -> dict:
    """Authenticate branding download via Bearer token, HttpOnly media cookie, or valid short-lived signature."""
    token: str | None = None
    auth_header = request.headers.get("authorization") or request.headers.get("Authorization")
    if auth_header and auth_header.strip().lower().startswith("bearer "):
        token = auth_header.strip().split(" ", 1)[1].strip()
    elif request.cookies.get("ofc360_media_token"):
        token = request.cookies.get("ofc360_media_token")

    if token:
        try:
            claims = decode_token(token)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired branding credentials.",
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc
        if claims.get("type") != "access":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token type.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        user_id = claims.get("sub")
        company_id = claims.get("company_id")
        iat = claims.get("iat", 0)
        if user_id:
            blacklisted, revoked_before = await redis_client.check_token_state(token, user_id)
            if blacklisted or (revoked_before is not None and iat <= revoked_before):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Session has been revoked.",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            active, reason = await _check_user_active_cached(
                uuid.UUID(str(user_id)),
                uuid.UUID(str(company_id)) if company_id else None,
                session,
            )
            if not active:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=reason)
        return claims

    if sig:
        try:
            payload = _branding_signer().loads(sig, max_age=3600)
        except (BadSignature, SignatureExpired) as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Expired or invalid branding media signature.",
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc
        if payload.get("kind") != kind or not payload.get("company_id"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid branding scope.")
        return {
            "company_id": payload["company_id"],
            "sub": payload.get("user_id"),
            "role": "hr_admin" if kind in {"stamp", "signature"} else "employee",
            "_signed_branding": True,
        }

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated. Please provide a valid Bearer token or active session.",
        headers={"WWW-Authenticate": "Bearer"},
    )


@router.get("/company-branding/{kind}", summary="Get authenticated company branding image")
@router.head("/company-branding/{kind}", summary="Check authenticated company branding image headers")
async def get_company_branding_image(
    kind: str,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    sig: str | None = None,
):
    if kind not in {"logo", "stamp", "signature"}:
        raise HTTPException(status_code=404, detail="Branding image not found.")
    claims = await _resolve_branding_claims(kind=kind, request=request, session=session, sig=sig)
    if (
        not claims.get("_signed_branding")
        and kind in {"stamp", "signature"}
        and str(claims.get("role") or "").lower()
        not in {"super_admin", "org_owner", "company_admin", "admin", "hr_admin", "hr_manager", "payroll_admin"}
    ):
        raise HTTPException(status_code=403, detail="Official seal or signature access required.")
    company_id = _get_company_id_from_claims(claims)
    if not company_id:
        raise HTTPException(status_code=403, detail="No company association found.")
    company = await session.scalar(select(Company).where(Company.id == company_id))
    if not company:
        raise HTTPException(status_code=404, detail="Company not found.")
    reference = branding_reference(company.company_profile or {}, kind)
    path = branding_file(reference, kind)
    if not path or not path.is_file():
        raise HTTPException(status_code=404, detail="Branding image missing. Re-upload it in Company Settings.")
    media_type = _detect_image_media_type(path)
    file_size = path.stat().st_size
    headers = {
        "Cache-Control": "private, no-store",
        "Content-Length": str(file_size),
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
    }
    if request.method == "HEAD":
        return Response(status_code=status.HTTP_200_OK, media_type=media_type, headers=headers)
    return FileResponse(path, media_type=media_type, headers=headers)


# ── Connect Shared Files ─────────────────────────────────────────────


@router.get(
    "/connect/{file_id}",
    summary="Download connect shared file (authenticated, tenant-scoped)",
)
async def download_connect_file(
    file_id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Download a connect shared file after validating tenant scope."""
    company_id = _get_company_id_from_claims(claims)
    if not company_id:
        raise HTTPException(status_code=403, detail="No company association found.")

    stmt = select(ConnectSharedFile).where(
        ConnectSharedFile.id == file_id,
        ConnectSharedFile.company_id == company_id,
    )
    res = await session.execute(stmt)
    file_record = res.scalar_one_or_none()

    if not file_record:
        raise HTTPException(status_code=404, detail="File not found or access denied.")

    # Resolve file path safely
    if file_record.file_path:
        file_path = Path(file_record.file_path)
    elif file_record.file_url:
        relative = file_record.file_url.lstrip("/")
        file_path = _safe_join(settings.UPLOAD_DIR, relative)
    else:
        raise HTTPException(status_code=404, detail="File not found on disk.")

    if not file_path or not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found on disk.")

    return FileResponse(
        path=str(file_path),
        filename=file_record.file_name,
        media_type=file_record.file_type or "application/octet-stream",
    )


# ── QR Codes (Job Application) ──────────────────────────────────────
# Note: QR codes for job applications are intentionally public for candidate scanning.
# They are generated on-demand and don't require authentication to download.
# If QR code privacy is needed in future, add a similar authenticated endpoint here.


# ── Face Attendance Images ──────────────────────────────────────────
# Note: Face attendance images are stored in S3/GCS object storage (biometric_storage.py)
# and accessed via presigned URLs. They are NOT served via local StaticFiles.
# No local download endpoint needed.