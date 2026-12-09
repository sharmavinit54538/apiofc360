"""Test configuration for root tests directory."""
import os
import pytest
import pytest_asyncio
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock

from app.core.config import settings
from app.db.database import AsyncSessionLocal, get_db_session
from app.main import app

USE_REAL_DB = bool(os.getenv("DATABASE_URL") or getattr(settings, "DATABASE_URL", None))

# Mock biometric storage for tests
@pytest.fixture(autouse=True)
def mock_biometric_storage():
    """Mock biometric storage for all tests."""
    with patch("app.attendance.utils.biometric_storage.get_biometric_storage") as mock_get_storage:
        mock_storage = MagicMock()
        mock_storage.upload_base64 = AsyncMock(return_value={
            "object_key": "biometric/face_attendance/2026/11/16/test_abc123.jpg",
            "bucket": "test-bucket",
            "size_bytes": 1024,
            "format": "JPEG",
            "dimensions": (100, 100),
            "uploaded_at": "2026-11-16T00:00:00+00:00",
        })
        mock_storage.upload_file = AsyncMock(return_value={
            "object_key": "biometric/face_attendance/2026/11/16/test_abc123.jpg",
            "bucket": "test-bucket",
            "size_bytes": 1024,
            "format": "JPEG",
            "dimensions": (100, 100),
            "uploaded_at": "2026-11-16T00:00:00+00:00",
        })
        mock_storage.generate_presigned_url = MagicMock(return_value="https://test-bucket.s3.amazonaws.com/presigned-url")
        mock_get_storage.return_value = mock_storage
        yield mock_storage


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    """Reset in-memory rate limiter cache before each test."""
    from app.core.rate_limiter import rate_limiter
    rate_limiter.reset()
    yield
    rate_limiter.reset()


@pytest.fixture(scope="session", autouse=True)
def mock_database():
    """Mock database connections for test collection when no real DB is configured."""
    if USE_REAL_DB:
        with patch("app.core.redis_client.redis_client.connect", new_callable=AsyncMock):
            with patch("app.core.redis_client.redis_client.disconnect", new_callable=AsyncMock):
                with patch("app.llm.client.get_llm_client", new_callable=MagicMock):
                    yield None
        return

    with patch("app.db.database.engine", new_callable=MagicMock) as mock_engine:
        mock_engine.connect = AsyncMock()
        mock_engine.begin = AsyncMock()
        mock_engine.dispose = AsyncMock()
        with patch("app.db.database.AsyncSessionLocal", new_callable=MagicMock):
            with patch("app.core.redis_client.redis_client.connect", new_callable=AsyncMock):
                with patch("app.core.redis_client.redis_client.disconnect", new_callable=AsyncMock):
                    with patch("app.llm.client.get_llm_client", new_callable=MagicMock):
                        yield mock_engine


def _create_mock_result(data=None):
    """Create a mock SQLAlchemy result object."""
    mock_result = MagicMock()
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = data or []
    mock_scalars.first.return_value = data[0] if data else None
    mock_scalars.scalar.return_value = data[0] if data else 0
    mock_scalars.one_or_none.return_value = data[0] if data else None
    mock_scalars.scalar_one_or_none.return_value = data[0] if data else None
    mock_scalars.scalar_one.return_value = data[0] if data else None
    mock_result.scalars.return_value = mock_scalars
    mock_result.scalar.return_value = data[0] if data else 0
    mock_result.scalar_one_or_none.return_value = data[0] if data else None
    mock_result.scalar_one.return_value = data[0] if data else None
    mock_result.first.return_value = data[0] if data else None
    return mock_result


@pytest.fixture(autouse=True)
def override_db_session():
    """Override get_db_session dependency for all tests when no real DB is configured."""
    if USE_REAL_DB:
        yield
        return

    from app.db.database import get_db_session
    from app.main import app
    
    mock_employee_count_result = _create_mock_result([0])
    mock_policy_docs_result = _create_mock_result([])
    
    async def mock_get_db_session():
        mock_session = AsyncMock()
        mock_session.execute = AsyncMock()
        async def execute_side_effect(stmt):
            stmt_str = str(stmt).lower()
            if "count" in stmt_str and "employee" in stmt_str:
                return mock_employee_count_result
            elif "companypolicydocument" in stmt_str or "policy" in stmt_str:
                return mock_policy_docs_result
            return _create_mock_result([])
        mock_session.execute.side_effect = execute_side_effect
        mock_session.commit = AsyncMock()
        mock_session.rollback = AsyncMock()
        mock_session.close = AsyncMock()
        mock_session.add = MagicMock()
        mock_session.refresh = AsyncMock()
        mock_session.delete = AsyncMock()
        yield mock_session
    
    app.dependency_overrides[get_db_session] = mock_get_db_session
    yield
    app.dependency_overrides.clear()


@pytest_asyncio.fixture(scope="session", autouse=True)
async def db_engine_lifecycle():
    """Dispose the shared async engine after the complete test session."""
    from app.db.database import engine
    yield
    await engine.dispose()


@pytest_asyncio.fixture
async def db_session():
    """Provide a real database session for integration tests (PostgreSQL).

    Rolls back all changes after each test to keep tests isolated.
    Requires DATABASE_URL to be configured (verified at import time).
    """
    if not USE_REAL_DB:
        pytest.skip("DATABASE_URL not configured; real DB tests skipped.")
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.rollback()
            await session.close()



