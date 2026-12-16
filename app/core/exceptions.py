"""Application exceptions and common error response handlers."""

import logging
import socket
from typing import Any

import asyncpg
from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import (
    IntegrityError,
    InterfaceError,
    OperationalError,
    SQLAlchemyError,
    TimeoutError as SATimeoutError,
)
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.field_encryption import FieldEncryptionError
from app.core.interview_paths import log_path
from app.db.database import DatabaseUnavailableError, _sanitize_db_error

logger = logging.getLogger(__name__)

ErrorList = list[dict[str, str | None]]


class AppException(Exception):
    """Base application exception rendered through the common response envelope."""

    def __init__(
        self,
        *,
        message: str,
        status_code: int = status.HTTP_400_BAD_REQUEST,
        code: str | None = None,
        errors: ErrorList | None = None,
        field: str | None = None,
        headers: dict[str, str] | None = None,
        retry_after: int | None = None,
    ) -> None:
        self.message = message
        self.status_code = status_code
        self.code = code
        self.errors = errors
        self.field = field
        self.headers = headers
        self.retry_after = retry_after
        super().__init__(message)


class ValidationException(AppException):
    """Business validation failure."""

    def __init__(self, *, message: str = "Validation failed.", code: str = "VALIDATION_FAILED", errors: ErrorList | None = None, field: str | None = None) -> None:
        super().__init__(message=message, status_code=status.HTTP_400_BAD_REQUEST, code=code, errors=errors, field=field)


class ConflictException(AppException):
    """Resource conflict failure."""

    def __init__(self, *, message: str, code: str = "CONFLICT", errors: ErrorList | None = None, field: str | None = None) -> None:
        super().__init__(message=message, status_code=status.HTTP_409_CONFLICT, code=code, errors=errors, field=field)


class DatabaseException(AppException):
    """Database operation failure."""

    def __init__(self, *, message: str = "Internal server error.", code: str = "DATABASE_ERROR") -> None:
        super().__init__(
            message=message,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code=code,
            errors=[{"field": None, "message": message}],
        )


class NotFoundException(AppException):
    """Resource not found failure."""

    def __init__(self, message: str = "Resource not found.", code: str = "NOT_FOUND", errors: ErrorList | None = None) -> None:
        super().__init__(message=message, status_code=status.HTTP_404_NOT_FOUND, code=code, errors=errors)


class BadRequestException(AppException):
    """Bad request exception."""

    def __init__(self, message: str, code: str = "BAD_REQUEST", errors: ErrorList | None = None) -> None:
        super().__init__(message=message, status_code=status.HTTP_400_BAD_REQUEST, code=code, errors=errors)


class ForbiddenException(AppException):
    """Forbidden access failure."""

    def __init__(self, message: str = "Access forbidden.", code: str = "FORBIDDEN", errors: ErrorList | None = None) -> None:
        super().__init__(message=message, status_code=status.HTTP_403_FORBIDDEN, code=code, errors=errors)


class UnauthorizedException(AppException):
    """Authentication required failure."""

    def __init__(self, message: str = "Authentication required.", code: str = "UNAUTHORIZED", errors: ErrorList | None = None) -> None:
        super().__init__(message=message, status_code=status.HTTP_401_UNAUTHORIZED, code=code, errors=errors)


class LLMUnavailableError(AppException):
    """LLM provider unavailable or returned empty response."""

    def __init__(
        self,
        message: str = "AI service is temporarily unavailable.",
        code: str = "LLM_UNAVAILABLE",
        *,
        reason: str | None = None,
        provider: str | None = None,
        model: str | None = None,
    ) -> None:
        details = []
        if reason:
            details.append(f"reason: {reason}")
        if provider:
            details.append(f"provider: {provider}")
        if model:
            details.append(f"model: {model}")
        detail_str = " | ".join(details) if details else "unknown"
        full_message = f"{message} (detail: {detail_str})"
        super().__init__(
            message=full_message,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code=code,
            errors=[{"field": "llm", "message": message}],
        )


def add_cors_headers(request: Request, response: JSONResponse) -> JSONResponse:
    """Inject CORS headers manually for exception responses."""
    import re
    from app.core.config import settings

    origin = request.headers.get("origin")
    if origin:
        cleaned_origin = str(origin).strip().strip("'\"").rstrip("/")
        is_allowed = False
        allowed_origins = [
            "http://localhost:8080",
            "http://127.0.0.1:8080",
            "https://ofc360.com",
            "https://www.ofc360.com",
            "https://api.ofc360.com",
            "https://app.ofc360.com",
            "https://ofc360.vercel.app",
        ]
        if hasattr(settings, "CORS_ORIGINS") and settings.CORS_ORIGINS:
            allowed_origins.extend(settings.CORS_ORIGINS)
        if getattr(settings, "ALLOWED_ORIGINS", None):
            allowed_origins.extend(settings.ALLOWED_ORIGINS)
        if getattr(settings, "BACKEND_CORS_ORIGINS", None):
            allowed_origins.extend(settings.BACKEND_CORS_ORIGINS)
        if getattr(settings, "DEV_CORS_ORIGINS", None):
            allowed_origins.extend(settings.DEV_CORS_ORIGINS)

        normalized_allowed = {str(o).strip().strip("'\"").rstrip("/") for o in allowed_origins if o}
        if cleaned_origin in normalized_allowed:
            is_allowed = True
        else:
            allowed_regex = r"https?://(localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|172\.(1[6-9]|2\d|3[0-1])\.\d+\.\d+)(:\d+)?"
            if re.match(allowed_regex, cleaned_origin):
                is_allowed = True

        if is_allowed:
            response.headers["Access-Control-Allow-Origin"] = cleaned_origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Access-Control-Expose-Headers"] = (
                "Authorization, Content-Type, Content-Disposition, X-Request-ID, X-Correlation-ID, X-Process-Time, X-RateLimit-Limit, X-RateLimit-Remaining"
            )
            response.headers["Vary"] = "Origin"

    return response


def _resolve_request_id(request: Request | None = None) -> str | None:
    """Resolve active X-Request-ID from request state or contextvars."""
    if request is not None:
        state_req = getattr(getattr(request, "state", None), "request_id", None)
        if state_req:
            return str(state_req)
        hdr_req = request.headers.get("x-request-id") or request.headers.get("X-Request-ID")
        if hdr_req:
            return str(hdr_req).strip()[:128] or None
    try:
        from app.middleware.request_id import get_current_request_id

        return get_current_request_id()
    except Exception:
        return None


def error_response_content(
    *,
    message: str,
    code: str | None = None,
    errors: ErrorList | None = None,
    field: str | None = None,
    request_id: str | None = None,
    retry_after: int | None = None,
) -> dict[str, Any]:
    """Build a common error response payload."""

    response_data: dict[str, Any] = {
        "success": False,
        "message": message,
        "data": None,
        "errors": errors or [{"field": field, "message": message}],
    }
    if code is not None:
        response_data["code"] = code
        response_data["error"] = {"code": code, "message": message}
    if field is not None:
        response_data["field"] = field
    if request_id is not None:
        response_data["request_id"] = request_id
    if retry_after is not None:
        response_data["retry_after"] = retry_after
    return response_data


def _extract_user_and_role(request: Request) -> tuple[str | None, str | None]:
    """Extract user_id and role from request state or Authorization header for error logging."""
    user_id = None
    role = None
    if hasattr(request.state, "user_claims") and request.state.user_claims:
        claims = request.state.user_claims
        user_id = claims.get("sub")
        role = claims.get("role")
        if user_id or role:
            return user_id, role

    auth_header = request.headers.get("authorization") or request.headers.get("Authorization")
    if auth_header and auth_header.strip().lower().startswith("bearer "):
        token = auth_header.strip().split(" ", 1)[1].strip()
        try:
            from jose import jwt
            # Extract claims without verifying exp/signature to identify user in logs
            claims = jwt.get_unverified_claims(token)
            if isinstance(claims, dict):
                user_id = claims.get("sub")
                role = claims.get("role")
        except Exception:
            pass
    return user_id, role


async def app_exception_handler(request: Request, exc: AppException) -> JSONResponse:
    """Render known application exceptions."""

    user_id, role = _extract_user_and_role(request)

    req_id = _resolve_request_id(request)
    log_msg = f"AppException on {request.method} {log_path(request.url.path)} | RequestID: {req_id} | User: {user_id} | Role: {role} | Status: {exc.status_code} | Msg: {exc.message}"
    if exc.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR:
        logger.error(log_msg)
    elif exc.status_code in (401, 403, 404):
        logger.info(log_msg)
    else:
        logger.warning(log_msg)

    response_headers = dict(getattr(exc, "headers", None) or {})
    if getattr(exc, "retry_after", None) is not None and "Retry-After" not in response_headers:
        response_headers["Retry-After"] = str(exc.retry_after)
    response = JSONResponse(
        status_code=exc.status_code,
        headers=response_headers or None,
        content=jsonable_encoder(
            error_response_content(
                message=exc.message,
                code=getattr(exc, "code", None),
                errors=exc.errors,
                field=getattr(exc, "field", None),
                request_id=req_id,
                retry_after=getattr(exc, "retry_after", None),
            )
        ),
    )
    return add_cors_headers(request, response)


async def request_validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Render Pydantic v2 request validation errors with human-readable messages.

    Improvements over the default FastAPI handler:
    - Logs the raw request body for debugging 422s
    - Converts Pydantic v2 error types into plain-English messages
    - Returns the first error's field at the top level for simple frontends
    - Includes all errors in the `errors` list
    """

    # ── Extract user identity from claims or Authorization header ───────────
    user_id, role = _extract_user_and_role(request)

    # ── Capture request body for logging (redacted on public PII-bearing endpoints) ─
    path_str = request.url.path or ""
    redact_body_log = path_str.startswith("/api/public/")
    body_preview: str = "<redacted>"
    if not redact_body_log:
        body_preview = "<unreadable>"
        try:
            raw_body = await request.body()
            body_preview = raw_body.decode("utf-8", errors="replace")[:500]
        except Exception:
            pass

    # ── Build human-readable error list ─────────────────────────────────────
    _FRIENDLY: dict[str, str] = {
        "missing":          "is required.",
        "string_too_short": "is too short.",
        "string_too_long":  "is too long.",
        "int_parsing":      "must be a valid integer.",
        "float_parsing":    "must be a valid number.",
        "uuid_parsing":     "must be a valid UUID (e.g. 3fa85f64-5717-4562-b3fc-2c963f66afa6).",
        "uuid_type":        "must be a valid UUID string.",
        "enum":             "has an invalid value.",
        "literal_error":    "has an invalid value.",
        "bool_parsing":     "must be true or false.",
        "value_error":      "",  # use the custom msg from the validator
        "json_invalid":     "Request body must be valid JSON.",
        "json_type":        "Request body must be a JSON object.",
    }

    errors: ErrorList = []
    for error in exc.errors():
        location = error.get("loc", ())
        # Strip FastAPI's internal location prefixes (body, query, path)
        field_parts = [str(p) for p in location if p not in {"body", "query", "path"}]
        field = ".".join(field_parts) if field_parts else None

        error_type = error.get("type", "")
        raw_msg = str(error.get("msg", "Invalid input")).removeprefix("Value error, ")

        # Build a friendly, field-specific message
        if error_type == "missing" and field:
            msg = f"{field} is required."
        elif error_type in ("uuid_parsing", "uuid_type") and field:
            msg = f"{field} must be a valid UUID (e.g. 3fa85f64-5717-4562-b3fc-2c963f66afa6)."
        elif error_type in ("literal_error", "enum") and field:
            # Extract the allowed values from the Pydantic context
            ctx = error.get("ctx", {})
            expected = ctx.get("expected", "")
            if expected:
                msg = f"{field} must be one of: {expected}."
            else:
                msg = f"{field} has an invalid value. {raw_msg}"
        elif error_type == "string_too_short" and field:
            ctx = error.get("ctx", {})
            min_len = ctx.get("min_length", 1)
            msg = f"{field} must be at least {min_len} character(s) long."
        elif error_type == "string_too_long" and field:
            ctx = error.get("ctx", {})
            max_len = ctx.get("max_length", "")
            msg = f"{field} must be at most {max_len} characters long."
        elif error_type in ("int_parsing", "int_type") and field:
            msg = f"{field} must be a valid integer."
        elif error_type in ("float_parsing", "float_type", "decimal_parsing") and field:
            msg = f"{field} must be a valid number."
        elif error_type == "greater_than_equal" and field:
            ctx = error.get("ctx", {})
            msg = f"{field} must be greater than or equal to {ctx.get('ge', '')}."
        elif error_type == "less_than_equal" and field:
            ctx = error.get("ctx", {})
            msg = f"{field} must be less than or equal to {ctx.get('le', '')}."
        elif error_type in ("json_invalid", "json_type"):
            msg = "Request body must be valid JSON."
            field = None
        else:
            friendly = _FRIENDLY.get(error_type, "")
            msg = f"{field} {friendly}".strip() if (field and friendly) else raw_msg

        errors.append({"field": field, "message": msg})

    # Use the first error as the top-level message for simple frontend consumption
    first = errors[0] if errors else {"field": None, "message": "Validation failed."}
    top_message = first["message"]

    logger.warning(
        "422 Validation error | %s %s | user=%s | role=%s | errors=%d | body=%s | details=%s",
        request.method,
        log_path(request.url.path),
        user_id,
        role,
        len(errors),
        body_preview,
        str([e.get("field") for e in errors]) if redact_body_log else str(errors),
    )

    req_id = _resolve_request_id(request)
    response_body = {
        "success": False,
        "message": top_message,
        "code": "VALIDATION_ERROR",
        "error": {"code": "VALIDATION_ERROR", "message": top_message},
        "field": first.get("field"),
        "data": None,
        "errors": errors,
    }
    if req_id:
        response_body["request_id"] = req_id

    response = JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content=jsonable_encoder(response_body),
    )
    return add_cors_headers(request, response)




async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Render HTTP exceptions with the common response envelope."""

    status_code = exc.status_code
    code = None
    detail_dict = {}
    if isinstance(exc.detail, dict):
        message = exc.detail.get("message", "Request failed.")
        code = exc.detail.get("code")
        detail_dict = exc.detail
    else:
        message = str(exc.detail) if exc.detail else "Request failed."

    user_id, role = _extract_user_and_role(request)

    req_id = _resolve_request_id(request)
    log_msg = f"HTTPException on {request.method} {log_path(request.url.path)} | RequestID: {req_id} | User: {user_id} | Role: {role} | Status: {status_code} | Msg: {message}"
    if status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR:
        logger.error(log_msg)
    elif status_code in (401, 403, 404):
        logger.info(log_msg)
    else:
        logger.warning(log_msg)

    effective_code = code or {
        status.HTTP_400_BAD_REQUEST: "BAD_REQUEST",
        status.HTTP_401_UNAUTHORIZED: "UNAUTHORIZED",
        status.HTTP_403_FORBIDDEN: "FORBIDDEN",
        status.HTTP_404_NOT_FOUND: "NOT_FOUND",
        status.HTTP_409_CONFLICT: "CONFLICT",
        status.HTTP_422_UNPROCESSABLE_ENTITY: "VALIDATION_ERROR",
        status.HTTP_429_TOO_MANY_REQUESTS: "RATE_LIMIT_EXCEEDED",
    }.get(status_code, f"HTTP_{status_code}")

    err_payload = error_response_content(message=message, code=effective_code, request_id=req_id)
    if detail_dict:
        for k, v in detail_dict.items():
            if k not in ("message", "code"):
                err_payload[k] = v

    # Backwards compatibility: FastAPI/Starlette's default HTTPException body is
    # ``{"detail": ...}`` and existing clients read that key directly.  Keep it
    # alongside the canonical envelope instead of dropping it.
    err_payload["detail"] = exc.detail if isinstance(exc.detail, dict) else message


    response = JSONResponse(
        status_code=status_code,
        headers=getattr(exc, "headers", None) or None,
        content=jsonable_encoder(err_payload),
    )
    return add_cors_headers(request, response)


def _classify_integrity_error(exc: IntegrityError) -> tuple[int, str, str]:
    """Map SQLAlchemy IntegrityError to a sanitized conflict response."""
    orig = getattr(exc, "orig", None)
    constraint_name = getattr(getattr(orig, "diag", None), "constraint_name", None) or getattr(orig, "constraint_name", None)
    if constraint_name == "ex_leave_requests_active_occupancy":
        return (status.HTTP_409_CONFLICT, "LEAVE_DATE_OVERLAP", "Leave dates overlap an active request.")
    if constraint_name == "uq_leave_requests_employee_idempotency":
        return (status.HTTP_409_CONFLICT, "DUPLICATE_LEAVE_REQUEST", "This leave request was already submitted.")
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    orig_name = type(orig).__name__.lower() if orig is not None else ""
    msg = str(orig or exc).lower()

    if sqlstate == "23505" or "unique" in orig_name or "duplicate" in msg or "unique constraint" in msg:
        return (
            status.HTTP_409_CONFLICT,
            "CONFLICT",
            "A record with these unique details already exists.",
        )
    if sqlstate == "23503" or "foreignkey" in orig_name or "foreign key" in msg:
        return (
            status.HTTP_409_CONFLICT,
            "REFERENCE_CONFLICT",
            "Referenced record does not exist or is currently in use.",
        )
    return (
        status.HTTP_409_CONFLICT,
        "INTEGRITY_CONFLICT",
        "Data integrity constraint violated.",
    )


def _is_db_unavailable_error(exc: BaseException) -> bool:
    """Return True when an error indicates DB connectivity, auth/bootstrap, or timeout outage."""
    if isinstance(
        exc,
        (
            DatabaseUnavailableError,
            OperationalError,
            InterfaceError,
            SATimeoutError,
            ConnectionError,
            TimeoutError,
            socket.gaierror,
            asyncpg.exceptions.PostgresConnectionError,
            asyncpg.exceptions.CannotConnectNowError,
            asyncpg.exceptions.TooManyConnectionsError,
            asyncpg.exceptions.ConnectionDoesNotExistError,
            asyncpg.exceptions.InterfaceError,
            asyncpg.exceptions.InvalidPasswordError,
            asyncpg.exceptions.InvalidCatalogNameError,
        ),
    ):
        return True
    orig = getattr(exc, "orig", None)
    if orig is not None and orig is not exc and _is_db_unavailable_error(orig):
        return True
    sqlstate = str(getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None) or getattr(exc, "sqlstate", None) or "")
    if sqlstate.startswith(("08", "57")) or sqlstate in {"53300", "28P01", "3D000"}:
        return True
    orig_name = type(orig).__name__.lower() if orig is not None else ""
    msg = _sanitize_db_error(orig or exc).lower()
    markers = (
        "connection",
        "timeout",
        "timed out",
        "refused",
        "closed",
        "too many clients",
        "cannot connect",
        "could not translate host",
        "name or service not known",
        "getaddrinfo",
    )
    return any(marker in orig_name or marker in msg for marker in markers)


async def field_encryption_exception_handler(request: Request, exc: FieldEncryptionError) -> JSONResponse:
    """Render field-encryption configuration/decryption errors without leaking keys or ciphertext."""
    user_id, role = _extract_user_and_role(request)
    logger.error(
        "Field encryption error on %s %s | User: %s | Role: %s | error=%s",
        request.method,
        log_path(request.url.path),
        user_id,
        role,
        str(exc),
        exc_info=exc,
    )
    msg = str(exc).lower()
    is_unavailable = any(
        term in msg
        for term in (
            "not configured",
            "required to read or write",
            "unavailable",
            "retain previous keys",
            "placeholder",
            "must be",
            "at least 32",
        )
    )
    status_code = (
        status.HTTP_503_SERVICE_UNAVAILABLE
        if is_unavailable
        else status.HTTP_500_INTERNAL_SERVER_ERROR
    )
    code = "FIELD_ENCRYPTION_UNAVAILABLE" if is_unavailable else "FIELD_ENCRYPTION_ERROR"
    public_msg = (
        "Encrypted data cannot be accessed because the required encryption key is unavailable."
        if is_unavailable
        else "Encrypted field could not be processed."
    )
    req_id = _resolve_request_id(request)
    response = JSONResponse(
        status_code=status_code,
        content=jsonable_encoder(
            error_response_content(message=public_msg, code=code, request_id=req_id)
        ),
    )
    return add_cors_headers(request, response)


async def database_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Render uncaught database exceptions with accurate status codes and without leaking internals."""

    user_id, role = _extract_user_and_role(request)
    req_id = _resolve_request_id(request)

    logger.error(
        "Database error on %s %s | RequestID: %s | User: %s | Role: %s | Type: %s | Detail: %s",
        request.method,
        log_path(request.url.path),
        req_id,
        user_id,
        role,
        type(exc).__name__,
        "billing query redacted" if any(p in request.url.path for p in ("/billing", "/payments")) else _sanitize_db_error(exc),
    )
    if isinstance(exc, IntegrityError):
        status_code, code, message = _classify_integrity_error(exc)
    elif _is_db_unavailable_error(exc):
        status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        code = "DATABASE_UNAVAILABLE"
        message = "Database service is temporarily unavailable. Please try again shortly."
    else:
        # Check for data truncation, invalid input syntax, or schema drift errors cleanly without leaking internals.
        orig = getattr(exc, "orig", None)
        sqlstate = str(getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None) or "")
        orig_msg = str(orig or exc).lower()
        if sqlstate == "22001" or "too long" in orig_msg or "truncat" in orig_msg:
            status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
            code = "DATA_TOO_LONG"
            message = "One or more field values exceed the maximum allowed length."
        elif sqlstate == "22P02" or "invalid input syntax" in orig_msg:
            status_code = status.HTTP_400_BAD_REQUEST
            code = "INVALID_INPUT"
            message = "Invalid identifier or input format."
        else:
            if sqlstate in {"42703", "42P01"}:
                logger.critical(
                    "Database schema mismatch detected on %s %s (sqlstate=%s, request_id=%s). Verify Alembic migrations are at head.",
                    request.method,
                    log_path(request.url.path),
                    sqlstate,
                    req_id,
                )
            status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
            code = "DATABASE_ERROR"
            message = "Internal server error."

    response = JSONResponse(
        status_code=status_code,
        content=jsonable_encoder(
            error_response_content(message=message, code=code, request_id=req_id)
        ),
    )
    return add_cors_headers(request, response)


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Render uncaught exceptions without leaking internals."""

    user_id, role = _extract_user_and_role(request)
    req_id = _resolve_request_id(request)

    logger.exception(
        "Unhandled error on %s %s | RequestID: %s | User: %s | Role: %s",
        request.method,
        log_path(request.url.path),
        req_id,
        user_id,
        role,
        exc_info=exc,
    )
    response = JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=jsonable_encoder(
            error_response_content(
                message="Internal server error.",
                code="INTERNAL_SERVER_ERROR",
                request_id=req_id,
            )
        ),
    )
    return add_cors_headers(request, response)


from pydantic import ValidationError, BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator


async def pydantic_validation_exception_handler(request: Request, exc: ValidationError) -> JSONResponse:
    """Map manual Pydantic ValidationError instances to standard 422 Unprocessable Entity response."""
    return await request_validation_exception_handler(request, RequestValidationError(exc.errors()))


def map_db_exception(exc: Exception) -> str:
    """Map database exceptions to user-friendly messages without leaking internals."""
    from sqlalchemy.exc import (
        IntegrityError,
        OperationalError,
        ProgrammingError,
        DBAPIError,
    )
    
    exc_type = type(exc).__name__
    msg = str(exc).lower()
    
    if isinstance(exc, IntegrityError) or "integrity" in msg:
        return "A data integrity constraint was violated (duplicate or foreign key)."
    if isinstance(exc, OperationalError) or "operational" in msg:
        return "Database operation failed. Please try again."
    if isinstance(exc, ProgrammingError) or "programming" in msg:
        return "Invalid database query."
    if isinstance(exc, DBAPIError) or "dbapi" in msg:
        return "Database connection error."
    if "timeout" in msg:
        return "Database query timed out."
    if "connection" in msg:
        return "Database connection failed."
    
    return "A database error occurred."


def install_exception_handlers(app: FastAPI) -> None:
    """Register global exception handlers on a FastAPI app."""

    app.add_exception_handler(AppException, app_exception_handler)
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)
    app.add_exception_handler(ValidationError, pydantic_validation_exception_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(FieldEncryptionError, field_encryption_exception_handler)
    app.add_exception_handler(DatabaseUnavailableError, database_exception_handler)
    app.add_exception_handler(asyncpg.PostgresError, database_exception_handler)
    app.add_exception_handler(SQLAlchemyError, database_exception_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)
