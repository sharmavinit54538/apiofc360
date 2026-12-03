"""Storage Service for safely handling document uploads, validation, and disk storage."""

from __future__ import annotations

import abc
import asyncio
import hashlib
import logging
import mimetypes
import os
import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from fastapi import UploadFile, status

from app.core.config import settings
from app.core.exceptions import AppException

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ALLOWED_DOCUMENT_SUBDIRS: tuple[str, ...] = (
    "documents",
    "onboarding_documents",
    "mobile-documents",
    "generated_documents",
)

# Allowed MIME types & extension map for Document Management
ALLOWED_MIME_TYPES = {
    "application/pdf": [".pdf"],
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": [".docx"],
    "application/msword": [".doc"],
    "application/x-zip-compressed": [".docx"],
    "application/zip": [".docx"],
    "application/octet-stream": [".pdf", ".docx", ".doc", ".png", ".jpg", ".jpeg"],
    "image/png": [".png"],
    "image/jpeg": [".jpg", ".jpeg"],
    "image/jpg": [".jpg", ".jpeg"],
}

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".doc", ".png", ".jpg", ".jpeg"}

MIME_BY_EXTENSION = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

INLINE_PREVIEW_MIME_TYPES = frozenset(
    {
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/webp",
    }
)

# File signatures (magic bytes) for strict content validation
FILE_SIGNATURES = {
    ".pdf": [b"%PDF"],
    ".docx": [b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"],
    ".doc": [b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"PK\x03\x04"],
    ".png": [b"\x89PNG\r\n\x1a\n"],
    ".jpg": [b"\xff\xd8\xff"],
    ".jpeg": [b"\xff\xd8\xff"],
}


def get_upload_root() -> Path:
    """Resolve configured UPLOAD_DIR consistently against the backend project root."""
    raw_dir = str(getattr(settings, "UPLOAD_DIR", "uploads") or "uploads").strip()
    cfg_path = Path(raw_dir)
    if cfg_path.is_absolute():
        return cfg_path.resolve()
    return (PROJECT_ROOT / cfg_path).resolve()


# Resolve upload root to an absolute path once for legacy callers and test monkeypatches
UPLOAD_ROOT_ABSOLUTE = str(get_upload_root())
DOCUMENTS_DIR_ABSOLUTE = str(get_upload_root() / "documents")
_INITIAL_UPLOAD_ROOT_ABSOLUTE = UPLOAD_ROOT_ABSOLUTE
_INITIAL_DOCUMENTS_DIR_ABSOLUTE = DOCUMENTS_DIR_ABSOLUTE
os.makedirs(DOCUMENTS_DIR_ABSOLUTE, exist_ok=True)


def _raise_invalid_path() -> None:
    raise AppException(
        message="Access denied: invalid file path traversal attempt.",
        status_code=status.HTTP_400_BAD_REQUEST,
    )


def _split_segments(raw_path: str) -> list[str]:
    return [seg for seg in re.split(r"[\\/]+", raw_path) if seg]


def _has_traversal_syntax(raw_path: str) -> bool:
    if "\x00" in raw_path:
        return True
    decoded = unquote(raw_path)
    if "\x00" in decoded:
        return True
    for variant in (raw_path, decoded):
        if variant.startswith("\\\\") or variant.startswith("//"):
            return True
        if ".." in _split_segments(variant):
            return True
    return False


def _looks_absolute_path(raw_path: str) -> bool:
    return (
        Path(raw_path).is_absolute()
        or bool(re.match(r"^[A-Za-z]:[\\/]", raw_path))
        or raw_path.startswith(("/", "\\"))
    )


class BaseStorageProvider(abc.ABC):
    """Abstract interface for storage backend (e.g. Local Disk, S3-compatible object store).
    
    Note: Local disk storage is not durable across container redeploys or ephemeral instances.
    In multi-instance production environments, an S3 / GCS-compatible provider implementing
    this interface should be plugged in.
    """

    @abc.abstractmethod
    async def save_stream(self, file: UploadFile, unique_filename: str) -> dict[str, Any]:
        """Stream uploaded file to destination, validating size and magic bytes."""
        raise NotImplementedError

    @abc.abstractmethod
    def delete_file(self, file_path: str) -> None:
        """Delete file from storage."""
        raise NotImplementedError

    @abc.abstractmethod
    def verify_safe_path(self, file_path: str) -> str:
        """Verify file path stays within allowed storage root to prevent directory traversal."""
        raise NotImplementedError


class LocalStorageProvider(BaseStorageProvider):
    """Local disk storage implementation with chunk streaming and magic byte validation."""

    def __init__(self, target_dir: str | None = None) -> None:
        self._explicit_target_dir = target_dir is not None
        if target_dir is not None:
            cfg = Path(target_dir)
            resolved = cfg.resolve() if cfg.is_absolute() else (PROJECT_ROOT / cfg).resolve()
            self.target_dir = str(resolved)
        elif DOCUMENTS_DIR_ABSOLUTE != _INITIAL_DOCUMENTS_DIR_ABSOLUTE:
            self.target_dir = str(Path(DOCUMENTS_DIR_ABSOLUTE).resolve())
        elif str(get_upload_root()) != _INITIAL_UPLOAD_ROOT_ABSOLUTE:
            self.target_dir = str((get_upload_root() / "documents").resolve())
        else:
            self.target_dir = DOCUMENTS_DIR_ABSOLUTE

    def verify_safe_path(self, file_path: str | os.PathLike[str] | None) -> str:
        if not file_path:
            _raise_invalid_path()
        raw = str(file_path).strip()
        if not raw or _has_traversal_syntax(raw):
            _raise_invalid_path()

        root = Path(self.target_dir).resolve()
        candidate_input = Path(raw)
        if _looks_absolute_path(raw):
            candidate = candidate_input.resolve()
        else:
            segments = _split_segments(raw)
            if segments and segments[0].lower() == "uploads" and not self._explicit_target_dir:
                # Paths beginning with uploads/ must anchor to PROJECT_ROOT, not target_dir/uploads/...
                candidate = (PROJECT_ROOT / candidate_input).resolve()
            else:
                project_candidate = (PROJECT_ROOT / candidate_input).resolve()
                if project_candidate.is_relative_to(root):
                    candidate = project_candidate
                else:
                    candidate = (root / candidate_input).resolve()

        if not candidate.is_relative_to(root):
            _raise_invalid_path()
        return str(candidate)

    def delete_file(self, file_path: str | None) -> None:
        if not file_path:
            return
        try:
            safe_path = self.verify_safe_path(file_path)
            if os.path.isfile(safe_path):
                os.remove(safe_path)
                logger.info("Cleaned up file at %s", safe_path)
        except Exception as exc:
            logger.warning("Could not delete file %s: %s", file_path, exc)

    async def save_stream(self, file: UploadFile, unique_filename: str) -> dict[str, Any]:
        os.makedirs(self.target_dir, exist_ok=True)
        file_path = os.path.join(self.target_dir, unique_filename)
        safe_path = self.verify_safe_path(file_path)

        max_size_bytes = getattr(settings, "MAX_DOCUMENT_FILE_SIZE_BYTES", 10 * 1024 * 1024)
        hasher = hashlib.sha256()
        total_bytes = 0
        first_chunk = True
        chunk_size = 64 * 1024  # 64 KB chunks

        ext = os.path.splitext(unique_filename)[1].lower()
        expected_sigs = FILE_SIGNATURES.get(ext, [])

        try:
            with open(safe_path, "wb") as f:
                while True:
                    res = file.read(chunk_size)
                    if hasattr(res, "__await__") or asyncio.iscoroutine(res):
                        chunk = await res
                    else:
                        chunk = res
                    if not chunk:
                        break

                    if first_chunk:
                        first_chunk = False
                        if len(chunk) == 0:
                            raise AppException(
                                message="Uploaded file is empty.",
                                status_code=status.HTTP_400_BAD_REQUEST,
                            )
                        # Magic byte verification
                        if expected_sigs:
                            valid_sig = any(chunk.startswith(sig) for sig in expected_sigs)
                            # Handle JPEG exif/jfif variants
                            if not valid_sig and ext in [".jpg", ".jpeg"] and (
                                chunk.startswith(b"\xff\xd8\xff\xe0") or chunk.startswith(b"\xff\xd8\xff\xe1")
                            ):
                                valid_sig = True
                            if not valid_sig:
                                raise AppException(
                                    message=f"File signature mismatch for extension '{ext}'. The file content does not match its claimed type.",
                                    status_code=status.HTTP_400_BAD_REQUEST,
                                )

                    total_bytes += len(chunk)
                    if total_bytes > max_size_bytes:
                        raise AppException(
                            message=f"File size exceeds maximum allowed limit of {max_size_bytes // (1024 * 1024)}MB.",
                            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        )

                    hasher.update(chunk)
                    f.write(chunk)

            if total_bytes == 0:
                raise AppException(
                    message="Uploaded file is empty.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            return {
                "file_path": safe_path,
                "file_size": total_bytes,
                "document_hash": hasher.hexdigest(),
            }

        except Exception:
            # Clean up partial file on failure
            if os.path.exists(safe_path):
                try:
                    os.remove(safe_path)
                except OSError:
                    pass
            raise


class StorageService:
    """Unified service for document upload validation, chunk streaming, and secure disk management."""

    def __init__(self, provider: BaseStorageProvider | None = None, target_dir: str | None = None) -> None:
        self.provider = provider or LocalStorageProvider(target_dir=target_dir)

    def sanitize_filename(self, filename: str | None) -> str:
        """Sanitize filename: strip directory traversal, control characters, null bytes, cap length to 255."""
        if not filename:
            return "document.pdf"

        if "\x00" in filename:
            raise AppException(message="Invalid filename: null bytes not allowed.", status_code=status.HTTP_400_BAD_REQUEST)

        # Basename and strip path separators
        clean_name = os.path.basename(filename)
        clean_name = clean_name.replace("/", "").replace("\\", "")
        # Remove non-printable control characters
        clean_name = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", clean_name)
        clean_name = clean_name.strip()
        if not clean_name:
            clean_name = "document.pdf"

        # Cap length 255 preserving extension
        if len(clean_name) > 255:
            base, ext = os.path.splitext(clean_name)
            clean_name = base[: 255 - len(ext)] + ext

        return clean_name

    def validate_file_metadata(self, file: UploadFile) -> tuple[str, str]:
        """Validate filename extension and MIME type allowlist. Returns (sanitized_filename, ext)."""
        filename = self.sanitize_filename(file.filename)
        ext = os.path.splitext(filename)[1].lower()

        if ext not in ALLOWED_EXTENSIONS:
            raise AppException(
                message=f"Unsupported file format '{ext}'. Allowed formats: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        content_type = (file.content_type or "").lower()
        if content_type and content_type not in ALLOWED_MIME_TYPES:
            raise AppException(
                message=f"Unsupported MIME type '{content_type}'.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        return filename, ext

    async def save_file(self, file: UploadFile) -> dict[str, Any]:
        """Validate and stream file to secure storage.
        
        Returns:
            dict with original_filename, stored_filename, file_path, file_size, mime_type, document_hash
        """
        filename, ext = self.validate_file_metadata(file)
        unique_name = f"{uuid.uuid4().hex}{ext}"

        res = await self.provider.save_stream(file, unique_name)
        mime_type = file.content_type or self.infer_mime_type(ext)

        return {
            "original_filename": filename,
            "stored_filename": unique_name,
            "file_path": res["file_path"],
            "file_size": res["file_size"],
            "mime_type": mime_type,
            "document_hash": res["document_hash"],
        }

    def delete_file(self, file_path: str | None) -> None:
        """Safely delete file from storage backend."""
        if not file_path:
            return
        if isinstance(self.provider, LocalStorageProvider) and not self.provider._explicit_target_dir:
            try:
                safe_path = self.resolve_document_path(file_path)
                if safe_path.is_file():
                    os.remove(safe_path)
                    logger.info("Cleaned up file at %s", safe_path)
                return
            except Exception as exc:
                logger.warning("Could not delete file %s: %s", file_path, exc)
                return
        self.provider.delete_file(file_path)

    def verify_safe_path(self, file_path: str) -> str:
        """Ensure file path is valid and within storage root."""
        return self.provider.verify_safe_path(file_path)

    def get_allowed_document_roots(self) -> list[Path]:
        """Return authorized absolute document directory roots for private employee/company documents."""
        if isinstance(self.provider, LocalStorageProvider) and self.provider._explicit_target_dir:
            return [Path(self.provider.target_dir).resolve()]

        upload_root = get_upload_root()
        candidates: list[Path] = []
        if DOCUMENTS_DIR_ABSOLUTE != _INITIAL_DOCUMENTS_DIR_ABSOLUTE:
            candidates.append(Path(DOCUMENTS_DIR_ABSOLUTE).resolve())
        elif isinstance(self.provider, LocalStorageProvider):
            candidates.append(Path(self.provider.target_dir).resolve())

        for subdir in ALLOWED_DOCUMENT_SUBDIRS:
            candidates.append((upload_root / subdir).resolve())

        mobile_env = (os.getenv("MOBILE_UPLOAD_DIR") or "").strip()
        if mobile_env and not _has_traversal_syntax(mobile_env):
            mp = Path(mobile_env)
            candidates.append(mp.resolve() if mp.is_absolute() else (PROJECT_ROOT / mp).resolve())

        seen: set[Path] = set()
        roots: list[Path] = []
        for candidate in candidates:
            if candidate not in seen:
                seen.add(candidate)
                roots.append(candidate)
        return roots

    def _active_subdir_root(self, subdir: str) -> Path:
        upload_root = get_upload_root()
        if subdir == "documents" and DOCUMENTS_DIR_ABSOLUTE != _INITIAL_DOCUMENTS_DIR_ABSOLUTE:
            return Path(DOCUMENTS_DIR_ABSOLUTE).resolve()
        return (upload_root / subdir).resolve()

    def _resolve_internal_storage_url(self, document_url: str, allowed_roots: list[Path]) -> Path | None:
        raw_url = document_url.strip()
        if not raw_url:
            return None
        if _has_traversal_syntax(raw_url):
            _raise_invalid_path()
        # Ignore API endpoint URLs or external URLs — only map legacy static-style internal storage URLs
        if raw_url.startswith("/api/") or "://" in raw_url:
            return None

        match = re.match(
            r"^/?(?:uploads/)?(documents|onboarding_documents|mobile-documents|generated_documents)/(.+)$",
            raw_url.replace("\\", "/"),
        )
        if not match:
            return None

        subdir, tail_str = match.groups()
        tail_segments = _split_segments(tail_str)
        if not tail_segments or ".." in tail_segments:
            _raise_invalid_path()
        sub_root = self._active_subdir_root(subdir)
        candidate = sub_root.joinpath(*tail_segments)
        resolved = candidate.resolve()
        if resolved == sub_root or not resolved.is_relative_to(sub_root):
            _raise_invalid_path()
        if os.path.lexists(candidate) and not any(resolved != r and resolved.is_relative_to(r) for r in allowed_roots):
            _raise_invalid_path()
        return resolved

    def resolve_document_path(self, file_path: str | None, document_url: str | None = None) -> Path:
        """Resolve a stored document path securely using pathlib within authorized document roots.

        Supports:
        - Current paths in configured upload roots (`documents`, `onboarding_documents`, `mobile-documents`, `generated_documents`)
        - Relative paths stored from older uploads (`uploads/onboarding_documents/...`, `onboarding_documents/...`, or bare filenames)
        - Legacy moved-workspace absolute paths (`D:\\new\\uploads\\onboarding_documents\\...`, `/old/root/uploads/documents/...`)

        Rejects traversal (`..`), null bytes, UNC paths, symlinks escaping authorized roots, and arbitrary off-root paths.
        """
        if file_path is not None and "\x00" in str(file_path):
            _raise_invalid_path()
        if document_url is not None and "\x00" in str(document_url):
            _raise_invalid_path()

        allowed_roots = self.get_allowed_document_roots()
        is_within = lambda p: any(p != root and p.is_relative_to(root) for root in allowed_roots)
        explicit_only = isinstance(self.provider, LocalStorageProvider) and self.provider._explicit_target_dir

        raw = str(file_path).strip() if file_path is not None else ""
        if not raw:
            if document_url:
                from_url = self._resolve_internal_storage_url(str(document_url), allowed_roots)
                if from_url is not None:
                    return from_url
            raise AppException(message="File missing from storage.", status_code=status.HTTP_404_NOT_FOUND)

        if _has_traversal_syntax(raw):
            _raise_invalid_path()

        segments = _split_segments(raw)
        if not segments:
            raise AppException(message="File missing from storage.", status_code=status.HTTP_404_NOT_FOUND)

        if _looks_absolute_path(raw):
            candidate = Path(raw)
            if os.path.lexists(candidate):
                resolved = candidate.resolve()
                if is_within(resolved):
                    return resolved
                # Existing file or symlink pointing outside authorized document roots is rejected
                _raise_invalid_path()

            resolved_direct = candidate.resolve()
            if is_within(resolved_direct):
                return resolved_direct

            # Safe remapping ONLY for legacy moved-workspace paths containing .../uploads/<allowed_subdir>/<tail>
            if not explicit_only:
                for idx in range(len(segments) - 3, -1, -1):
                    if segments[idx].lower() == "uploads" and segments[idx + 1] in ALLOWED_DOCUMENT_SUBDIRS:
                        subdir = segments[idx + 1]
                        tail = segments[idx + 2 :]
                        if not tail or ".." in tail:
                            _raise_invalid_path()
                        sub_root = self._active_subdir_root(subdir)
                        mapped = sub_root.joinpath(*tail)
                        mapped_resolved = mapped.resolve()
                        if mapped_resolved == sub_root or not mapped_resolved.is_relative_to(sub_root):
                            _raise_invalid_path()
                        if os.path.lexists(mapped) and not is_within(mapped_resolved):
                            _raise_invalid_path()
                        return mapped_resolved

            _raise_invalid_path()

        # Relative paths stored in DB
        first = segments[0].lower()
        if not explicit_only and len(segments) >= 3 and first == "uploads" and segments[1] in ALLOWED_DOCUMENT_SUBDIRS:
            sub_root = self._active_subdir_root(segments[1])
            candidate = sub_root.joinpath(*segments[2:])
            resolved = candidate.resolve()
            if resolved == sub_root or not resolved.is_relative_to(sub_root):
                _raise_invalid_path()
            if os.path.lexists(candidate) and not is_within(resolved):
                _raise_invalid_path()
            return resolved

        if not explicit_only and len(segments) >= 2 and segments[0] in ALLOWED_DOCUMENT_SUBDIRS:
            sub_root = self._active_subdir_root(segments[0])
            candidate = sub_root.joinpath(*segments[1:])
            resolved = candidate.resolve()
            if resolved == sub_root or not resolved.is_relative_to(sub_root):
                _raise_invalid_path()
            if os.path.lexists(candidate) and not is_within(resolved):
                _raise_invalid_path()
            return resolved

        if len(segments) == 1:
            filename = segments[0]
            for root in allowed_roots:
                probe = root / filename
                if os.path.lexists(probe):
                    resolved = probe.resolve()
                    if resolved == root or not is_within(resolved):
                        _raise_invalid_path()
                    return resolved
            default_cand = allowed_roots[0] / filename
            default_resolved = default_cand.resolve()
            if default_resolved == allowed_roots[0] or not is_within(default_resolved):
                _raise_invalid_path()
            return default_resolved

        _raise_invalid_path()

    def resolve_existing_document_file(self, file_path: str | None, document_url: str | None = None) -> Path:
        """Resolve a stored document path securely and verify an actual regular file exists on disk."""
        resolved = self.resolve_document_path(file_path=file_path, document_url=document_url)
        if resolved.is_dir():
            _raise_invalid_path()
        if not resolved.is_file():
            raise AppException(message="File missing from storage.", status_code=status.HTTP_404_NOT_FOUND)
        return resolved

    @staticmethod
    def infer_mime_type(ext: str, file_path: str | os.PathLike[str] | None = None) -> str:
        ext_clean = (ext or "").lower().strip()
        if ext_clean in MIME_BY_EXTENSION:
            return MIME_BY_EXTENSION[ext_clean]
        if file_path is not None:
            path_obj = Path(file_path)
            if path_obj.suffix.lower() in MIME_BY_EXTENSION:
                return MIME_BY_EXTENSION[path_obj.suffix.lower()]
            try:
                with open(path_obj, "rb") as fh:
                    head = fh.read(16)
                if head.startswith(b"%PDF"):
                    return "application/pdf"
                if head.startswith(b"\x89PNG\r\n\x1a\n"):
                    return "image/png"
                if head.startswith(b"\xff\xd8\xff"):
                    return "image/jpeg"
                if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                    return "image/webp"
            except OSError:
                pass
            guessed, _ = mimetypes.guess_type(str(path_obj))
            if guessed:
                return guessed
        return "application/octet-stream" if ext_clean else "application/pdf"

    @staticmethod
    def is_inline_preview_mime(media_type: str) -> bool:
        return (media_type or "").split(";", 1)[0].strip().lower() in INLINE_PREVIEW_MIME_TYPES

    @staticmethod
    def build_content_disposition(filename: str, *, inline: bool) -> str:
        clean = re.sub(r'[\r\n"\\]+', "_", (filename or "document.pdf").strip()) or "document.pdf"
        disposition = "inline" if inline else "attachment"
        ascii_fallback = clean.encode("ascii", "ignore").decode("ascii").strip() or "document"
        if ascii_fallback != clean:
            return f"{disposition}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(clean)}"
        return f'{disposition}; filename="{clean}"'