"""Secure attachment validation and private storage helpers for announcements."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import uuid

from app.core.config import settings
from app.core.exceptions import AppException

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 10 MB

ALLOWED_EXTENSION_MIMES: dict[str, frozenset[str]] = {
    ".pdf": frozenset({"application/pdf"}),
    ".png": frozenset({"image/png"}),
    ".jpg": frozenset({"image/jpeg", "image/pjpeg"}),
    ".jpeg": frozenset({"image/jpeg", "image/pjpeg"}),
    ".webp": frozenset({"image/webp"}),
    ".txt": frozenset({"text/plain"}),
    ".csv": frozenset({"text/csv", "application/csv", "text/plain", "application/vnd.ms-excel"}),
    ".doc": frozenset({"application/msword", "application/octet-stream"}),
    ".docx": frozenset(
        {"application/vnd.openxmlformats-officedocument.wordprocessingml.document", "application/zip"}
    ),
    ".xls": frozenset({"application/vnd.ms-excel", "application/octet-stream"}),
    ".xlsx": frozenset(
        {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "application/zip"}
    ),
    ".ppt": frozenset({"application/vnd.ms-powerpoint", "application/octet-stream"}),
    ".pptx": frozenset(
        {"application/vnd.openxmlformats-officedocument.presentationml.presentation", "application/zip"}
    ),
}

CANONICAL_MIME_BY_EXTENSION: dict[str, str] = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\-\u0900-\u097F ]+")


def _validation_error(field: str, message: str) -> AppException:
    return AppException(
        message=message,
        status_code=422,
        code="VALIDATION_FAILED",
        field=field,
        errors=[{"field": field, "message": message}],
    )


def sanitize_original_filename(filename: str | None) -> str:
    raw = os.path.basename((filename or "").strip())
    raw = raw.replace("\x00", "")
    cleaned = _SAFE_FILENAME_RE.sub("_", raw).strip(" .")
    return (cleaned or "attachment")[:200]


def validate_attachment_bytes(
    *,
    filename: str | None,
    content_type: str | None,
    content: bytes,
) -> tuple[str, str, str]:
    """Validate extension, MIME type, file size, and magic bytes.

    Returns `(safe_original_filename, canonical_mime_type, sha256_hex)`.
    """
    safe_name = sanitize_original_filename(filename)
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_EXTENSION_MIMES:
        raise _validation_error(
            "attachments",
            f"Unsupported attachment type '{ext or 'unknown'}'. Allowed: PDF, PNG, JPG, WEBP, DOC/DOCX, XLS/XLSX, PPT/PPTX, TXT, CSV.",
        )

    if not content:
        raise _validation_error("attachments", "Attachment file cannot be empty.")
    if len(content) > MAX_ATTACHMENT_BYTES:
        raise _validation_error(
            "attachments",
            f"Attachment '{safe_name}' exceeds maximum size limit of 10 MB.",
        )

    claimed_mime = (content_type or "").split(";", 1)[0].strip().lower()
    if claimed_mime and claimed_mime not in ALLOWED_EXTENSION_MIMES[ext]:
        # Allow application/octet-stream only when magic bytes strictly verify below
        if claimed_mime != "application/octet-stream":
            raise _validation_error(
                "attachments",
                f"Attachment MIME type '{claimed_mime}' does not match extension '{ext}'.",
            )

    # Executable signature guard
    if content.startswith((b"MZ", b"\x7fELF", b"#!")):
        raise _validation_error("attachments", "Executable or script files are strictly prohibited.")

    # Magic-byte verification by extension
    if ext == ".pdf":
        if not content[:1024].lstrip().startswith(b"%PDF-"):
            raise _validation_error("attachments", "Invalid PDF header signature.")
        if b"/JavaScript" in content or b"/JS " in content:
            raise _validation_error("attachments", "Active JavaScript inside PDF attachments is not allowed.")
    elif ext == ".png" and not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise _validation_error("attachments", "Invalid PNG header signature.")
    elif ext in {".jpg", ".jpeg"} and not content.startswith(b"\xff\xd8\xff"):
        raise _validation_error("attachments", "Invalid JPEG header signature.")
    elif ext == ".webp" and not (content.startswith(b"RIFF") and content[8:12] == b"WEBP"):
        raise _validation_error("attachments", "Invalid WEBP header signature.")
    elif ext in {".docx", ".xlsx", ".pptx"} and not content.startswith(b"PK\x03\x04"):
        raise _validation_error("attachments", f"Invalid {ext.upper()} archive header signature.")
    elif ext in {".doc", ".xls", ".ppt"} and not content.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise _validation_error("attachments", f"Invalid {ext.upper()} compound document signature.")
    elif ext in {".txt", ".csv"} and b"\x00" in content[:4096]:
        raise _validation_error("attachments", "Binary payload detected inside text/CSV attachment.")

    digest = hashlib.sha256(content).hexdigest()
    return safe_name, CANONICAL_MIME_BY_EXTENSION[ext], digest


def private_announcement_upload_root() -> Path:
    base = Path(settings.UPLOAD_DIR or "uploads").resolve()
    root = base / "private_announcements"
    root.mkdir(parents=True, exist_ok=True)
    return root


def build_attachment_storage_path(
    company_id: uuid.UUID,
    announcement_id: uuid.UUID,
    extension: str,
) -> tuple[str, Path]:
    root = private_announcement_upload_root()
    target_dir = (root / str(company_id) / str(announcement_id)).resolve()
    if root not in target_dir.parents and target_dir != root:
        raise ValueError("Invalid attachment storage target directory.")
    target_dir.mkdir(parents=True, exist_ok=True)
    stored_filename = f"{uuid.uuid4().hex}{extension.lower()}"
    target_path = (target_dir / stored_filename).resolve()
    return stored_filename, target_path
