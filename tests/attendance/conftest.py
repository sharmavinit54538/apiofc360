"""Isolated PostgreSQL 18 + storage test environment for tests/attendance/*."""

from __future__ import annotations

import os
from unittest.mock import patch
import uuid

from cryptography.fernet import Fernet
import pytest

import app.attendance.utils.biometric_storage as storage_mod
from app.core.config import settings
import app.db.database as db_mod
from tests.attendance_pg_harness import (
    bind_app_to_database,
    run_alembic,
    start_temp_postgres18,
    stop_temp_postgres18,
)


@pytest.fixture(scope="module", autouse=True)
async def isolated_attendance_pg_module(request):
    """Boot a disposable migrated PG18 DB for async attendance tests unless opted out."""
    if os.getenv("TEST_USE_EXISTING_DB") == "1":
        yield
        return

    # Pure unit test modules (like test_face_quality_region.py) don't need Postgres booted
    if not any("async" in str(item.function) or pytest.mark.asyncio in getattr(item, "own_markers", []) for item in request.session.items if item.module == request.module):
        # Fallback check: only boot PG18 for integration modules using AsyncClient / AsyncSessionLocal
        if "test_face_quality_region" in str(request.module.__name__):
            yield
            return

    cluster = start_temp_postgres18()
    run_alembic(["upgrade", "head"], cluster["sync_url"])

    old_key = settings.BIOMETRIC_ENCRYPTION_KEY
    old_req = settings.FACE_LIVENESS_REQUIRED
    settings.BIOMETRIC_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")
    settings.FACE_LIVENESS_REQUIRED = False

    old_url, old_engine, iso_engine = await bind_app_to_database(cluster["async_url"])

    async def _fake_up(self, image_base64: str, prefix: str = "face", metadata=None):
        return {"object_key": f"biometric/face_attendance/{prefix}/{uuid.uuid4().hex}.jpg", "bucket": "test"}

    async def _fake_up_file(self, file_obj, prefix: str = "face", filename: str = "face.jpg", metadata=None):
        return {"object_key": f"biometric/face_attendance/{prefix}/{uuid.uuid4().hex}.jpg", "bucket": "test"}

    async def _fake_del(self, object_key: str) -> bool:
        return True

    with (
        patch.object(storage_mod.BiometricStorage, "upload_base64", new=_fake_up),
        patch.object(storage_mod.BiometricStorage, "upload_file", new=_fake_up_file),
        patch.object(storage_mod.BiometricStorage, "delete_object", new=_fake_del),
        patch.object(storage_mod.BiometricStorage, "generate_presigned_url", return_value="https://signed.local/obj.jpg"),
    ):
        try:
            yield cluster
        finally:
            await iso_engine.dispose()
            db_mod.engine = old_engine
            db_mod.AsyncSessionLocal.configure(bind=old_engine)
            settings.DATABASE_URL = old_url
            os.environ["DATABASE_URL"] = old_url
            settings.BIOMETRIC_ENCRYPTION_KEY = old_key
            settings.FACE_LIVENESS_REQUIRED = old_req
            stop_temp_postgres18(cluster)
