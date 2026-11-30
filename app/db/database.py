import asyncio
import logging
import re
import socket
import ssl
from collections.abc import AsyncGenerator
from typing import Any

import asyncpg
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import settings

logger = logging.getLogger(__name__)

_URI_CREDS_RE = re.compile(r"([a-zA-Z0-9+._-]+://[^:\s/]+:)([^@\s]+)(@)")


class DatabaseUnavailableError(Exception):
    """Raised when the PostgreSQL database cannot be reached or initialized."""


def _sanitize_db_error(exc: BaseException) -> str:
    """Return an error string guaranteed to strip embedded DSN credentials."""
    return _URI_CREDS_RE.sub(r"\1[MASKED]\3", str(exc))


def _first_query_val(query: Any, key: str) -> str | None:
    val = query.get(key)
    if isinstance(val, (list, tuple)):
        return str(val[-1]) if val else None
    return str(val) if val is not None else None


def should_force_ipv4(host: str) -> bool:
    """
    Determine whether to force manual IPv4 resolution for database hostname.

    - Automatically SKIPPED for Render internal hosts (starts with 'dpg-' or contains '.render.com' / '.internal')
      or when running in Render environment.
    - Only enabled if settings.FORCE_IPV4_DB is explicitly set to True (opt-in fallback for legacy
      Supabase-style direct connections with IPv6 routing issues).
    """
    is_render_host = host.startswith("dpg-") or ".render.com" in host or host.endswith(".internal")
    is_render_env = settings.ENVIRONMENT.lower() in ("render", "production", "staging")

    if is_render_host or is_render_env:
        return False

    return bool(getattr(settings, "FORCE_IPV4_DB", False))


async def get_asyncpg_connection() -> asyncpg.Connection:
    """
    Custom asynchronous creator for SQLAlchemy's create_async_engine.

    Render internal networking (e.g. hostnames matching dpg-xxxxx-a) uses standard IPv4/dual-stack routing
    and does not require manual IP resolution. Manual IPv4 resolution using raw IP addresses breaks TLS/SNI
    handshakes ('No SNI information found') when SSL is enabled.

    This function uses direct hostname connections by default, while retaining an opt-in IPv4 forcing workaround
    (via FORCE_IPV4_DB=True) for legacy providers (e.g. Supabase direct connections with IPv6 issues).
    """
    if not settings.DATABASE_URL:
        raise DatabaseUnavailableError("DATABASE_URL is not configured.")
    try:
        db_url = make_url(settings.DATABASE_URL)
    except Exception as exc:
        raise DatabaseUnavailableError(f"Invalid DATABASE_URL configuration ({type(exc).__name__}).") from exc

    host = db_url.host or "localhost"
    port = db_url.port or 5432

    # Handle SSL configuration from URL query parameters and Render external host defaults
    ssl_mode = _first_query_val(db_url.query, "sslmode")
    ssl_param = _first_query_val(db_url.query, "ssl")
    ssl_setting: Any = None

    if ssl_mode:
        mode = ssl_mode.strip().lower()
        if mode in ("disable", "off", "0", "false"):
            ssl_setting = False
        elif mode in ("allow", "prefer", "require", "verify-ca", "verify-full"):
            ssl_setting = mode
        else:
            ssl_setting = "require"
    elif ssl_param:
        param = ssl_param.strip().lower()
        if param in ("false", "disable", "off", "0"):
            ssl_setting = False
        elif param in ("true", "require", "on", "1"):
            ssl_setting = "require"
        else:
            ssl_setting = ssl_param
    elif ".render.com" in host.lower():
        # External Render Postgres URLs require TLS even when ?sslmode=require is omitted.
        ssl_setting = "require"

    timeout_val = _first_query_val(db_url.query, "timeout") or _first_query_val(db_url.query, "connect_timeout")
    try:
        connect_timeout = float(timeout_val) if timeout_val else min(float(getattr(settings, "DB_POOL_TIMEOUT", 10.0) or 10.0), 10.0)
    except (TypeError, ValueError):
        connect_timeout = 10.0

    # Determine if IPv4 forcing workaround should be used
    use_ipv4_workaround = should_force_ipv4(host)

    if not use_ipv4_workaround:
        logger.debug("Using direct connection (no IPv4 workaround) for database host: %s", host)
        kwargs: dict[str, Any] = {
            "host": host,
            "port": port,
            "user": db_url.username,
            "password": db_url.password,
            "database": db_url.database,
            "timeout": connect_timeout,
            "server_settings": {
                "statement_timeout": "15000",  # 15 second statement timeout
            },
        }
        if ssl_setting is not None:
            kwargs["ssl"] = ssl_setting

        try:
            return await asyncpg.connect(**kwargs)
        except (OSError, TimeoutError, asyncio.TimeoutError, asyncpg.PostgresError) as exc:
            raise DatabaseUnavailableError(
                f"PostgreSQL connection failed for host '{host}:{port}' ({type(exc).__name__})"
            ) from exc

    # Legacy IPv4-forcing workaround (for direct IPv6-only resolution issues e.g. Supabase)
    logger.debug("Using IPv4-forced connection with SNI-preserving SSL context for database host: %s", host)
    loop = asyncio.get_running_loop()
    try:
        addr_info = await loop.getaddrinfo(
            host,
            port,
            family=socket.AF_INET,
            type=socket.SOCK_STREAM,
        )
    except Exception as exc:
        raise DatabaseUnavailableError(
            f"Failed to resolve IPv4 address for database host '{host}' ({type(exc).__name__})"
        ) from exc

    if not addr_info:
        raise DatabaseUnavailableError(f"No IPv4 address could be resolved for database host '{host}'.")

    ipv4_address = addr_info[0][4][0]

    kwargs = {
        "host": ipv4_address,
        "port": port,
        "user": db_url.username,
        "password": db_url.password,
        "database": db_url.database,
        "timeout": connect_timeout,
        "server_settings": {
            "statement_timeout": "15000",  # 15 second statement timeout
        },
    }

    if ssl_setting is not None and ssl_setting is not False:
        ssl_ctx = ssl.create_default_context()
        if ssl_setting not in ("verify-ca", "verify-full"):
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE
        kwargs["ssl"] = ssl_ctx
    elif ssl_setting is False:
        kwargs["ssl"] = False

    try:
        return await asyncpg.connect(**kwargs)
    except (OSError, TimeoutError, asyncio.TimeoutError, asyncpg.PostgresError) as exc:
        raise DatabaseUnavailableError(
            f"PostgreSQL connection failed for host '{host}:{port}' ({type(exc).__name__})"
        ) from exc


logger.info(
    "Initializing SQLAlchemy AsyncEngine (pool_size=%d, max_overflow=%d, pool_recycle=%d)",
    settings.DB_POOL_SIZE,
    settings.DB_MAX_OVERFLOW,
    settings.DB_POOL_RECYCLE,
)

engine: AsyncEngine = create_async_engine(
    settings.DATABASE_URL,
    async_creator=get_asyncpg_connection,
    echo=settings.DB_ECHO and not settings.is_production,
    hide_parameters=True,
    pool_pre_ping=True,
    pool_use_lifo=True,   # Better connection reuse pattern
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_timeout=settings.DB_POOL_TIMEOUT,
    pool_recycle=settings.DB_POOL_RECYCLE,
)

logger.info("Initializing async_sessionmaker (expire_on_commit=False, autoflush=False)")
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """Yield an async database session for request-scoped dependency injection."""
    logger.debug("[DB Lifecycle] Creating new AsyncSession from sessionmaker...")
    async with AsyncSessionLocal() as session:
        logger.debug("[DB Lifecycle] AsyncSession created & active (id=%s). Yielding session...", id(session))
        try:
            yield session
            logger.debug("[DB Lifecycle] Request execution completed. Session active: %s", session.is_active)
        except (DatabaseUnavailableError, SQLAlchemyError, DBAPIError, asyncpg.PostgresError) as db_exc:
            logger.error(
                "[DB Lifecycle] DBAPI/Query exception during session execution (id=%s): %s (%s). Executing rollback...",
                id(session),
                type(db_exc).__name__,
                _sanitize_db_error(db_exc),
            )
            try:
                await session.rollback()
            except Exception:
                pass
            logger.debug("[DB Lifecycle] Rollback completed for session id=%s", id(session))
            raise
        except (HTTPException, StarletteHTTPException, RequestValidationError):
            # HTTPException/StarletteHTTPException/RequestValidationError are expected business logic responses
            # (e.g., 409 ALREADY_CHECKED_IN, 400 validation errors, 422 unprocessable entity).
            # Roll back the transaction quietly without logging as a database error.
            if session.is_active:
                try:
                    await session.rollback()
                except Exception:
                    pass
            raise
        except Exception:
            # Quiet rollback for other non-database exceptions (e.g., AppException, validation errors)
            # without logging database ERROR traces.
            if session.is_active:
                try:
                    await session.rollback()
                except Exception:
                    pass
            raise
        finally:
            logger.debug("[DB Lifecycle] Closing AsyncSession (id=%s)...", id(session))
            await session.close()
            logger.debug("[DB Lifecycle] AsyncSession closed (id=%s).", id(session))


from sqlalchemy import event
from sqlalchemy.orm import Session, with_loader_criteria
from app.db.base import tenant_id_ctx, Base

# Cache: set of ORM classes that have a company_id column (built lazily once)
_tenant_classes: set | None = None


def _get_tenant_classes() -> set:
    """Lazily build and cache the set of ORM classes with company_id."""
    global _tenant_classes
    if _tenant_classes is None:
        _tenant_classes = set()
        for mapper in list(Base.registry.mappers):
            cls = mapper.class_
            if hasattr(cls, "company_id"):
                _tenant_classes.add(cls)
    return _tenant_classes


from app.db.tenant_enforcement import enforce_statement, enforce_flush
event.listen(Session, "do_orm_execute", enforce_statement)
event.listen(Session, "before_flush", enforce_flush)
async_session_factory = AsyncSessionLocal
