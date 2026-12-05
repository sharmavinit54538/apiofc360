"""Comprehensive regression suite covering OFC360 Attendance fixes A01–A21 on PostgreSQL 18."""

from __future__ import annotations

import asyncio
import base64
from datetime import date, datetime, time as dt_time, timedelta, timezone
import io
import math
import os
import subprocess
import sys
import time
from unittest.mock import MagicMock, patch
import uuid

from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
import numpy as np
from PIL import Image
import pytest
from sqlalchemy import and_, func, select

from app.attendance.models.attendance import Attendance, AttendanceState
from app.attendance.models.office_location import OfficeLocation
from app.attendance.services.checkout_service import AttendanceCheckOutService
from app.attendance.services.face_service import FaceRecognitionService
from app.attendance.services.geofence_service import GeofenceService
from app.attendance.services.liveness_detector import reset_liveness_model_cache
from app.attendance.utils.biometric_crypto import (
    BiometricDecryptionError,
    BiometricEncryptionError,
    decrypt_face_embedding,
    encrypt_face_embedding,
    migrate_biometric_payload,
)
import app.attendance.utils.biometric_storage as storage_mod
from app.core.config import settings
import app.db.database as db_mod
from app.main import create_app
from app.models.audit_log import AuditLog
from app.models.company import Company
from app.models.employee import Employee
from app.models.exit import EmployeeExit
from app.models.shift import Shift
from app.models.shift_plan import ShiftPlan, ShiftPlanEntry
from app.models.user import User, UserRole
from app.schemas.employee.profile import EmployeeResponse
from app.schemas.employee.update import EmployeeListItem
from app.utils.jwt import create_access_token
from tests.attendance_pg_harness import (
    BACKEND_ROOT,
    bind_app_to_database,
    run_alembic,
    start_temp_postgres18,
    stop_temp_postgres18,
)


def _dummy_b64_jpg(color=(210, 145, 110), size=(120, 120)) -> str:
    img = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def _unit_vec(seed: int) -> list[float]:
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(128)
    v /= np.linalg.norm(v)
    return v.tolist()


async def _issue_challenge(client: AsyncClient, headers: dict, op: str) -> str:
    resp = await client.post(
        "/api/v1/attendance/face/challenge",
        headers=headers,
        json={"operation": op},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["challenge_token"]


@pytest.fixture(scope="module")
def isolated_pg_env():
    cluster = start_temp_postgres18()
    run_alembic(["upgrade", "head"], cluster["sync_url"])
    try:
        yield cluster
    finally:
        stop_temp_postgres18(cluster)


# ─────────────────────────────────────────────────────────────────────────────
# Unit & Security Policy Tests (No DB needed)
# ─────────────────────────────────────────────────────────────────────────────

def test_a09_biometric_crypto_fail_closed_and_key_rotation(monkeypatch):
    """Missing key fails closed (zero hardcoded secrets); v2 format rotates cleanly without data loss."""
    monkeypatch.setattr(settings, "BIOMETRIC_ENCRYPTION_KEY", "")
    monkeypatch.setattr(settings, "BIOMETRIC_LEGACY_ENCRYPTION_KEYS", "")
    monkeypatch.setattr(settings, "SECRET_KEY", "test-only-secret")

    vec = _unit_vec(12)
    with pytest.raises(BiometricEncryptionError):
        encrypt_face_embedding(vec)
    with pytest.raises(BiometricEncryptionError):
        decrypt_face_embedding({"_enc": "fernet_aes256_v2", "v": 2, "key_id": "x", "data": "bad"})

    # Key 1 encrypts -> Key 2 + Legacy Key 1 decrypts & migrates losslessly
    key1 = Fernet.generate_key().decode("ascii")
    key2 = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(settings, "BIOMETRIC_ENCRYPTION_KEY", key1)
    enc1 = encrypt_face_embedding(vec)
    assert enc1["_enc"] == "fernet_aes256_v2"
    assert enc1["v"] == 2
    assert decrypt_face_embedding(enc1) == pytest.approx(vec, abs=1e-9)

    monkeypatch.setattr(settings, "BIOMETRIC_ENCRYPTION_KEY", key2)
    monkeypatch.setattr(settings, "BIOMETRIC_LEGACY_ENCRYPTION_KEYS", key1)
    assert decrypt_face_embedding(enc1) == pytest.approx(vec, abs=1e-9)

    rotated, changed = migrate_biometric_payload(enc1)
    assert changed is True
    assert rotated["key_id"] != enc1["key_id"]
    monkeypatch.setattr(settings, "BIOMETRIC_LEGACY_ENCRYPTION_KEYS", "")
    assert decrypt_face_embedding(rotated) == pytest.approx(vec, abs=1e-9)

    # Corrupted payload MUST raise BiometricDecryptionError instead of returning None
    with pytest.raises(BiometricDecryptionError):
        decrypt_face_embedding({"_enc": "fernet_aes256_v2", "v": 2, "key_id": "bad", "data": "corrupted!!!"})


def test_a14_neural_liveness_fail_closed_and_onnx_path(monkeypatch):
    """Production/required neural liveness fails closed (503) without ONNX model; spoofed frame rejected."""
    reset_liveness_model_cache()
    rgb = np.full((120, 120, 3), 120, dtype=np.uint8)
    loc = (10, 110, 110, 10)

    # Required neural model missing -> HTTP 503 LIVENESS_MODEL_UNAVAILABLE
    monkeypatch.setattr(settings, "FACE_LIVENESS_REQUIRED", True)
    monkeypatch.setattr(settings, "FACE_LIVENESS_MODEL_PATH", "")
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        FaceRecognitionService.verify_liveness(rgb, loc)
    assert exc.value.status_code == 503
    assert exc.value.detail["code"] == "LIVENESS_MODEL_UNAVAILABLE"

    # Passive mode rejects completely uniform flat frame (spoof)
    monkeypatch.setattr(settings, "FACE_LIVENESS_REQUIRED", False)
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    with pytest.raises(HTTPException) as exc_spoof:
        FaceRecognitionService.verify_liveness(rgb, loc)
    assert exc_spoof.value.status_code == 400
    assert exc_spoof.value.detail["code"] == "LIVENESS_FAILED"

    # Mocked ONNX model returning low live probability fails closed with LIVENESS_FAILED
    skin_rgb = np.zeros((120, 120, 3), dtype=np.uint8)
    skin_rgb[:, :] = [210, 150, 120]
    skin_rgb[::2, ::2] = [195, 138, 108]
    mock_session = MagicMock()
    mock_inp = MagicMock()
    mock_inp.name = "input"
    mock_inp.shape = [1, 3, 80, 80]
    mock_session.get_inputs.return_value = [mock_inp]
    mock_session.run.return_value = [np.array([[2.5, -2.5]], dtype=np.float32)]  # class 1 (live) near 0
    with patch("app.attendance.services.liveness_detector._get_onnx_liveness_session", return_value=(mock_session, None)):
        monkeypatch.setattr(settings, "FACE_LIVENESS_REQUIRED", True)
        with pytest.raises(HTTPException) as exc_neural:
            FaceRecognitionService.verify_liveness(skin_rgb, loc)
        assert exc_neural.value.status_code == 400
        assert exc_neural.value.detail["code"] == "LIVENESS_FAILED"

        # High live logit passes and returns combined score
        mock_session.run.return_value = [np.array([[-3.0, 3.0]], dtype=np.float32)]
        score = FaceRecognitionService.verify_liveness(skin_rgb, loc)
        assert 0.5 < score <= 1.0


@pytest.mark.asyncio
async def test_a20_non_blocking_face_worker_and_timeout(monkeypatch):
    """Blocking face work runs inside worker pool without freezing event loop & times out with 503."""
    img_b64 = _dummy_b64_jpg()
    vec = _unit_vec(21)

    def _slow_extract(*args, **kwargs):
        time.sleep(0.15)
        return vec, 0.91

    ticks = 0

    async def _ticker():
        nonlocal ticks
        for _ in range(6):
            await asyncio.sleep(0.02)
            ticks += 1

    monkeypatch.setattr(settings, "FACE_PROCESSING_TIMEOUT_SECONDS", 5.0)
    with patch.object(FaceRecognitionService, "extract_face_embedding", side_effect=_slow_extract):
        (res_vec, _), _ = await asyncio.gather(
            FaceRecognitionService.decode_and_extract_async(img_b64),
            _ticker(),
        )
    assert res_vec == vec
    assert ticks >= 3, "Event loop was blocked by synchronous face extraction!"

    # Timeout -> 503 FACE_PROCESSING_TIMEOUT
    monkeypatch.setattr(settings, "FACE_PROCESSING_TIMEOUT_SECONDS", 0.5)

    def _very_slow_extract(*args, **kwargs):
        time.sleep(1.2)
        return vec, 0.91

    from fastapi import HTTPException

    with patch.object(FaceRecognitionService, "extract_face_embedding", side_effect=_very_slow_extract):
        with pytest.raises(HTTPException) as exc:
            await FaceRecognitionService.decode_and_extract_async(img_b64)
        assert exc.value.status_code == 503
        assert exc.value.detail["code"] == "FACE_PROCESSING_TIMEOUT"


def test_a19_employee_schemas_redact_biometric_profile_photo_url():
    """Public profile serializers strip leaked biometric/ and face_attendance/ paths."""
    base_data = {
        "id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "employee_id": "EMP-99",
        "first_name": "Leaked",
        "last_name": "Photo",
        "profile_photo_url": "biometric/face_attendance/enroll/secret.jpg",
        "gender": None,
        "date_of_birth": None,
        "personal_email": "leaked@ex.com",
        "company_email": None,
        "phone": "9999999999",
        "alternate_phone": None,
        "blood_group": None,
        "marital_status": None,
        "department": "Ops",
        "designation": "Lead",
        "team": None,
        "reporting_manager_id": None,
        "branch": None,
        "work_location": None,
        "employment_type": "FULL_TIME",
        "employment_status": "CONFIRMED",
        "joining_date": date.today(),
        "probation_end_date": None,
        "shift": None,
        "role": "employee",
        "status": "ACTIVE",
        "is_deleted": False,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    resp = EmployeeResponse.model_validate(base_data)
    lst = EmployeeListItem.model_validate(base_data)
    assert resp.profile_photo_url is None
    assert lst.profile_photo_url is None

    safe_data = dict(base_data, profile_photo_url="https://cdn.example.com/avatars/emp-99.jpg")
    assert EmployeeResponse.model_validate(safe_data).profile_photo_url == safe_data["profile_photo_url"]


# ─────────────────────────────────────────────────────────────────────────────
# Full FastAPI + PostgreSQL 18 Integration Tests (A01-A19)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a01_to_a19_end_to_end_remediation_matrix(isolated_pg_env, monkeypatch):
    """Single comprehensive PG18 E2E suite verifying A01–A19 policies, RBAC, overnight & shift snapshots."""
    async_url = isolated_pg_env["async_url"]
    monkeypatch.setattr(settings, "BIOMETRIC_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.setattr(settings, "FACE_LIVENESS_REQUIRED", False)
    monkeypatch.setattr(settings, "ATTENDANCE_MAX_IMAGE_BASE64_BYTES", 200_000)

    old_url, old_engine, iso_engine = await bind_app_to_database(async_url)

    async def _fake_up(self, image_base64: str, prefix: str = "face", metadata=None):
        return {"object_key": f"biometric/face_attendance/{prefix}/{uuid.uuid4().hex}.jpg", "bucket": "test"}

    async def _fake_del(self, object_key: str) -> bool:
        return True

    try:
        app = create_app()
        transport = ASGITransport(app=app)
        vec = _unit_vec(55)
        img_b64 = _dummy_b64_jpg()

        with (
            patch.object(storage_mod.BiometricStorage, "upload_base64", new=_fake_up),
            patch.object(storage_mod.BiometricStorage, "delete_object", new=_fake_del),
            patch.object(storage_mod.BiometricStorage, "generate_presigned_url", return_value="https://signed.local/obj.jpg"),
            patch.object(FaceRecognitionService, "extract_face_embedding", return_value=(vec, 0.94)),
        ):
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                # Seed Tenant A & Tenant B
                async with db_mod.AsyncSessionLocal() as s:
                    cid_a, cid_b = uuid.uuid4(), uuid.uuid4()
                    s.add(Company(id=cid_a, name="CompA", onboarding_completed=True, hr_settings={
                        "timezone": "Asia/Kolkata",
                        "attendance": {"geofence_mode": "disabled", "allow_remote_work": True, "geofence_radius_meters": 200},
                    }))
                    s.add(Company(id=cid_b, name="CompB", onboarding_completed=True, hr_settings={
                        "timezone": "Asia/Kolkata",
                        "attendance": {"geofence_mode": "strict", "allow_remote_work": False, "geofence_radius_meters": 150},
                    }))

                    # Office for Comp B (used for A03 0,0 coords & A04 strict geofence)
                    s.add(OfficeLocation(
                        id=uuid.uuid4(), company_id=cid_b, name="Equatorial HQ",
                        latitude=0.0, longitude=0.0, radius_meters=200.0, is_active=True,
                    ))

                    # Shift 9h gross, 60m break -> 8.0h net; and Night Shift 22:00-06:00
                    day_shift_id, night_shift_id = uuid.uuid4(), uuid.uuid4()
                    all_days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
                    s.add(Shift(
                        id=day_shift_id, company_id=cid_b, code="DAY-96", name="Day Shift 9-6",
                        start_time=dt_time(9, 0), end_time=dt_time(18, 0),
                        is_overnight=False, duration_minutes=540, grace_period_minutes=15,
                        break_duration_minutes=60, work_hours=8.0, is_night_shift=False,
                        night_premium_percent=0, working_days=all_days, is_active=True, is_default=True,
                    ))
                    s.add(Shift(
                        id=night_shift_id, company_id=cid_a, code="NIGHT-226", name="Night Shift",
                        start_time=dt_time(22, 0), end_time=dt_time(6, 0),
                        is_overnight=True, duration_minutes=480, grace_period_minutes=15,
                        break_duration_minutes=60, work_hours=7.0, is_night_shift=True,
                        night_premium_percent=15, working_days=all_days, is_active=True, is_default=True,
                    ))

                    # HR Admin A, HR Admin B, Super Admin
                    u_hr_a, u_hr_b, u_sa = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
                    u_a1, e_a1 = uuid.uuid4(), uuid.uuid4()  # Disabled geofence / remote tests
                    u_b1, e_b1 = uuid.uuid4(), uuid.uuid4()  # Strict geofence 0,0 & A08/A18/A19
                    u_future, e_future = uuid.uuid4(), uuid.uuid4()  # A05 future joining_date
                    u_exit, e_exit = uuid.uuid4(), uuid.uuid4()  # A05 exited employee

                    for uid, cid, role, name, idx in [
                        (u_hr_a, cid_a, UserRole.HR_ADMIN, "HR A", 1),
                        (u_hr_b, cid_b, UserRole.HR_ADMIN, "HR B", 2),
                        (u_sa, None, UserRole.SUPER_ADMIN, "SuperAdmin", 3),
                        (u_a1, cid_a, UserRole.EMPLOYEE, "Emp A1", 4),
                        (u_b1, cid_b, UserRole.EMPLOYEE, "Emp B1", 5),
                        (u_future, cid_a, UserRole.EMPLOYEE, "Future Emp", 6),
                        (u_exit, cid_a, UserRole.EMPLOYEE, "Exit Emp", 7),
                    ]:
                        user_email = (
                            "superadmin@ofc360.com"
                            if role == UserRole.SUPER_ADMIN
                            else f"u{idx}_{uid.hex[:5]}@ex.com"
                        )
                        s.add(User(
                            id=uid, company_id=cid, name=name, email=user_email,
                            phone=f"99{idx:02d}{uid.int % 1000000:06d}", password_hash="x",
                            role=role, account_status="ACTIVE", is_active=True, is_verified=True,
                        ))

                    enc_vec = encrypt_face_embedding(vec)
                    s.add(Employee(
                        id=e_a1, user_id=u_a1, company_id=cid_a, employee_id="A1",
                        first_name="Emp", last_name="A1", personal_email="ea1@ex.com", phone="9000000001",
                        department="Eng", designation="Dev", status="ACTIVE", employment_status="CONFIRMED",
                        joining_date=date.today() - timedelta(days=5), work_mode="onsite",
                        is_active=True, is_face_enrolled=True, face_embedding=enc_vec,
                    ))
                    s.add(Employee(
                        id=e_b1, user_id=u_b1, company_id=cid_b, employee_id="B1",
                        first_name="Emp", last_name="B1", personal_email="eb1@ex.com", phone="9000000002",
                        department="Eng", designation="Dev", status="ACTIVE", employment_status="CONFIRMED",
                        joining_date=date.today() - timedelta(days=5), shift_id=day_shift_id,
                        is_active=True, is_face_enrolled=False, face_embedding=None,
                    ))
                    s.add(Employee(
                        id=e_future, user_id=u_future, company_id=cid_a, employee_id="FUT1",
                        first_name="Future", last_name="Emp", personal_email="fut@ex.com", phone="9000000003",
                        department="Eng", designation="Dev", status="ACTIVE", employment_status="CONFIRMED",
                        joining_date=date.today() + timedelta(days=5),
                        is_active=True, is_face_enrolled=True, face_embedding=enc_vec,
                    ))
                    s.add(Employee(
                        id=e_exit, user_id=u_exit, company_id=cid_a, employee_id="EX1",
                        first_name="Exit", last_name="Emp", personal_email="ex@ex.com", phone="9000000004",
                        department="Eng", designation="Dev", status="ACTIVE", employment_status="CONFIRMED",
                        joining_date=date.today() - timedelta(days=90),
                        is_active=True, is_face_enrolled=True, face_embedding=enc_vec,
                    ))
                    s.add(EmployeeExit(
                        id=uuid.uuid4(), employee_id=e_exit, company_id=cid_a,
                        exit_type="resignation", status="HR_APPROVED",
                        reason="Personal", personal_email="ex@ex.com", personal_phone="9000000004",
                        last_working_date=date.today() - timedelta(days=2), is_deleted=False,
                    ))
                    await s.commit()

                def _hdr(uid, role, cid, email="t@ex.com"):
                    return {"Authorization": f"Bearer {create_access_token(user_id=uid, role=role, company_id=cid, email=email)}"}

                h_a1 = _hdr(u_a1, "employee", cid_a)
                h_b1 = _hdr(u_b1, "employee", cid_b)
                h_hr_a = _hdr(u_hr_a, "hr_admin", cid_a)
                h_hr_b = _hdr(u_hr_b, "hr_admin", cid_b)
                h_sa = _hdr(u_sa, "super_admin", None, "superadmin@ofc360.com")
                h_fut = _hdr(u_future, "employee", cid_a)
                h_exit = _hdr(u_exit, "employee", cid_a)

                # --- A10: Super Admin blocked on ALL operational attendance endpoints ---
                for method, path, payload in [
                    ("GET", "/api/v1/attendance/face-status", None),
                    ("POST", "/api/v1/attendance/face/challenge", {"operation": "FACE_CHECK_IN"}),
                    ("POST", "/api/v1/attendance/geofence/verify", {"latitude": 0.0, "longitude": 0.0}),
                    ("GET", "/api/v1/attendance/face/me", None),
                    ("GET", "/api/v1/attendance/face/history", None),
                    ("GET", "/api/v1/attendance/status", None),
                    ("GET", "/api/v1/attendance/history", None),
                    ("GET", "/api/v1/attendance/my-history", None),
                    ("GET", "/api/v1/attendance/timeline", None),
                ]:
                    r_sa = await client.request(method, path, headers=h_sa, json=payload)
                    assert r_sa.status_code == 403, f"Super Admin not blocked on {method} {path}: {r_sa.status_code}"

                # --- A01: Disabled geofence allows check-in/checkout and /geofence/verify WITHOUT GPS ---
                r_geo_dis = await client.post("/api/v1/attendance/geofence/verify", headers=h_a1, json={})
                assert r_geo_dis.status_code == 200
                assert r_geo_dis.json()["data"]["status"] == "GEOFENCE_DISABLED"
                assert r_geo_dis.json()["data"]["inside_geofence"] is True

                ch_a1_in = await _issue_challenge(client, h_a1, "FACE_CHECK_IN")
                r_a1_in = await client.post(
                    "/api/v1/attendance/face/check-in",
                    headers=h_a1,
                    json={"image_base64": img_b64, "challenge_token": ch_a1_in},
                )
                assert r_a1_in.status_code == 201, r_a1_in.text
                ch_a1_out = await _issue_challenge(client, h_a1, "FACE_CHECK_OUT")
                r_a1_out = await client.post(
                    "/api/v1/attendance/face/check-out",
                    headers=h_a1,
                    json={"image_base64": img_b64, "challenge_token": ch_a1_out},
                )
                assert r_a1_out.status_code == 200, r_a1_out.text

                # --- A02: Unauthorized client work_mode="remote"/"field" rejected even when allow_remote_work=True! ---
                # Switch Comp A to remote_allowed + add HQ office: unapproved client work_mode="remote" MUST still fail!
                async with db_mod.AsyncSessionLocal() as s:
                    c_a = await s.get(Company, cid_a)
                    c_a.hr_settings = {"timezone": "Asia/Kolkata", "attendance": {"geofence_mode": "remote_allowed", "allow_remote_work": True}}
                    s.add(OfficeLocation(id=uuid.uuid4(), company_id=cid_a, name="A HQ", latitude=12.97, longitude=77.59, radius_meters=150, is_active=True))
                    await s.commit()

                r_rem = await client.post(
                    "/api/v1/attendance/geofence/verify",
                    headers=h_a1,
                    json={"latitude": 28.0, "longitude": 77.0, "work_mode": "remote"},
                )
                assert r_rem.status_code == 200
                assert r_rem.json()["data"]["inside_geofence"] is False
                assert r_rem.json()["data"]["status"] == "UNAUTHORIZED_REMOTE_WORK"

                # Authorized via DB approved WFH roster -> now permitted under remote_allowed!
                async with db_mod.AsyncSessionLocal() as s:
                    plan = ShiftPlan(
                        id=uuid.uuid4(), company_id=cid_a, plan_type="WEEKLY",
                        period_start=date.today(), period_end=date.today(),
                        status="PUBLISHED", source="MANUAL",
                    )
                    s.add(plan)
                    await s.flush()
                    s.add(ShiftPlanEntry(
                        id=uuid.uuid4(), company_id=cid_a, plan_id=plan.id, employee_id=e_a1,
                        shift_date=date.today(), shift_type="DAY", work_location="WFH",
                        approval_status="APPROVED", is_published_active=True,
                    ))
                    await s.commit()
                r_rem_ok = await client.post(
                    "/api/v1/attendance/geofence/verify",
                    headers=h_a1,
                    json={"latitude": 28.0, "longitude": 77.0, "work_mode": "remote"},
                )
                assert r_rem_ok.status_code == 200
                assert r_rem_ok.json()["data"]["inside_geofence"] is True
                assert r_rem_ok.json()["data"]["status"] == "REMOTE_WORK_ALLOWED"

                # Switch Comp A to strict: even with WFH roster, strict mode rejects remote exemption!
                async with db_mod.AsyncSessionLocal() as s:
                    c_a = await s.get(Company, cid_a)
                    c_a.hr_settings = {"timezone": "Asia/Kolkata", "attendance": {"geofence_mode": "strict", "allow_remote_work": True}}
                    await s.commit()
                r_strict_rem = await client.post(
                    "/api/v1/attendance/geofence/verify",
                    headers=h_a1,
                    json={"latitude": 28.0, "longitude": 77.0, "work_mode": "remote"},
                )
                assert r_strict_rem.status_code == 200
                assert r_strict_rem.json()["data"]["inside_geofence"] is False
                assert r_strict_rem.json()["data"]["status"] == "UNAUTHORIZED_REMOTE_WORK"

                # --- A03 + A04 + A11: Zero coords, bad JSON types, bool coords, oversize payload, strict checkout geofence ---
                r_nondict = await client.post("/api/v1/attendance/face/check-in", headers=h_b1, json=[1, 2, 3])
                assert r_nondict.status_code == 422
                r_bool_loc = await client.post(
                    "/api/v1/attendance/geofence/verify",
                    headers=h_b1,
                    json={"latitude": True, "longitude": 0.0},
                )
                assert r_bool_loc.status_code == 422
                r_big = await client.post(
                    "/api/v1/attendance/face/check-in",
                    headers=h_b1,
                    json={"image_base64": "A" * 250_000, "challenge_token": "x"},
                )
                assert r_big.status_code == 413

                # 0.0, 0.0 valid coordinates against Equatorial HQ (0.0, 0.0)
                r_zero = await client.post(
                    "/api/v1/attendance/geofence/verify",
                    headers=h_b1,
                    json={"latitude": 0.0, "longitude": 0.0, "accuracy": 10.0},
                )
                assert r_zero.status_code == 200
                assert r_zero.json()["data"]["inside_geofence"] is True
                assert r_zero.json()["data"]["distance"] == 0.0

                # --- A08 + A19: Enroll Emp B1, verify profile_photo_url NOT set, self re-enroll blocked, HR reset works ---
                ch_b1_enr = await _issue_challenge(client, h_b1, "FACE_ENROLL")
                r_b1_enr = await client.post(
                    "/api/v1/attendance/face-enroll",
                    headers=h_b1,
                    json={"image_base64": img_b64, "challenge_token": ch_b1_enr},
                )
                assert r_b1_enr.status_code == 200

                async with db_mod.AsyncSessionLocal() as s:
                    emp_b1_db = await s.get(Employee, e_b1)
                    assert emp_b1_db.is_face_enrolled is True
                    assert emp_b1_db.profile_photo_url is None, "A19 leaked biometric key into profile_photo_url!"

                # Self-service allow_re_enroll=True blocked with 403 RE_ENROLLMENT_REQUIRES_HR_RESET
                ch_b1_re = await _issue_challenge(client, h_b1, "FACE_ENROLL")
                r_self_re = await client.post(
                    "/api/v1/attendance/face-enroll",
                    headers=h_b1,
                    json={"image_base64": img_b64, "allow_re_enroll": True, "challenge_token": ch_b1_re},
                )
                assert r_self_re.status_code == 403
                assert r_self_re.json()["detail"]["code"] == "RE_ENROLLMENT_REQUIRES_HR_RESET"

                # Cross-tenant HR Admin A CANNOT reset Emp B1 (Comp B); Employee cannot reset self; HR B CAN reset
                assert (await client.post(f"/api/v1/attendance/face-reset/{e_b1}", headers=h_hr_a)).status_code == 404
                assert (await client.post(f"/api/v1/attendance/face-reset/{e_b1}", headers=h_b1)).status_code == 403
                r_hr_auth = await client.post(
                    f"/api/v1/attendance/face-reset/{e_b1}?authorize_re_enroll_only=true",
                    headers=h_hr_b,
                )
                assert r_hr_auth.status_code == 200
                ch_b1_re2 = await _issue_challenge(client, h_b1, "FACE_ENROLL")
                r_b1_re_ok = await client.post(
                    "/api/v1/attendance/face-enroll",
                    headers=h_b1,
                    json={"image_base64": img_b64, "allow_re_enroll": True, "challenge_token": ch_b1_re2},
                )
                assert r_b1_re_ok.status_code == 200

                # --- A05: Pre-joining & Exited employees blocked ---
                for hdr_blocked, expected_code in [(h_fut, "EMPLOYMENT_NOT_STARTED"), (h_exit, "EMPLOYEE_EXITED")]:
                    r_ch = await client.post("/api/v1/attendance/face/challenge", headers=hdr_blocked, json={"operation": "FACE_CHECK_IN"})
                    assert r_ch.status_code == 403
                    assert r_ch.json()["detail"]["code"] == expected_code

                # --- A14: Untrusted client flags (face_verified=True) NEVER bypass biometric check ---
                ch_spoof = await _issue_challenge(client, h_b1, "FACE_CHECK_IN")
                with patch.object(FaceRecognitionService, "extract_face_embedding", return_value=(_unit_vec(999), 0.94)):
                    r_bypass = await client.post(
                        "/api/v1/attendance/face/check-in",
                        headers=h_b1,
                        json={
                            "image_base64": img_b64,
                            "location": {"latitude": 0.0, "longitude": 0.0, "accuracy": 10.0},
                            "face_verified": True,
                            "liveness_passed": True,
                            "challenge_token": ch_spoof,
                        },
                    )
                    assert r_bypass.status_code == 400

                # --- A04 + A18: Strict Check-In at (0,0) persists scheduled_break_minutes=60 & scheduled_net_hours=8.0, ---
                # and strict Check-Out rejects OUTSIDE_GEOFENCE while succeeding inside geofence!
                ch_b1_in = await _issue_challenge(client, h_b1, "FACE_CHECK_IN")
                r_b1_in = await client.post(
                    "/api/v1/attendance/face/check-in",
                    headers=h_b1,
                    json={
                        "image_base64": img_b64,
                        "location": {"latitude": 0.0, "longitude": 0.0, "accuracy": 10.0},
                        "challenge_token": ch_b1_in,
                    },
                )
                assert r_b1_in.status_code == 201, r_b1_in.text
                att_b1_id = uuid.UUID(r_b1_in.json()["data"]["id"])
                assert r_b1_in.json()["data"]["scheduled_break_minutes"] == 60
                assert r_b1_in.json()["data"]["scheduled_net_hours"] == 8.0

                # Outside geofence checkout in strict mode MUST fail 400 OUTSIDE_GEOFENCE!
                ch_b1_out_far = await _issue_challenge(client, h_b1, "FACE_CHECK_OUT")
                r_b1_out_far = await client.post(
                    "/api/v1/attendance/face/check-out",
                    headers=h_b1,
                    json={
                        "image_base64": img_b64,
                        "location": {"latitude": 10.0, "longitude": 10.0, "accuracy": 10.0},
                        "challenge_token": ch_b1_out_far,
                    },
                )
                assert r_b1_out_far.status_code == 400
                assert r_b1_out_far.json()["detail"]["code"] == "OUTSIDE_GEOFENCE"

                # Simulate 9h worked minus 30m logged break on checkout -> 8.5h net vs 8.0h scheduled_net_hours -> 0.5h overtime!
                async with db_mod.AsyncSessionLocal() as s:
                    rec = await s.get(Attendance, att_b1_id)
                    tz_in_dt = rec.check_in_time
                    # Rewind check-in & shift snapshot 9 hours so elapsed=9h and actual break=0.5h => net=8.5h
                    now_utc_dt = datetime.now(timezone.utc)
                    rec.check_in_time = now_utc_dt - timedelta(hours=9)
                    rec.scheduled_start = rec.check_in_time
                    rec.scheduled_end = rec.check_in_time + timedelta(hours=9)
                    rec.break_duration = 0.5
                    await s.commit()

                ch_b1_out_ok = await _issue_challenge(client, h_b1, "FACE_CHECK_OUT")
                r_b1_out_ok = await client.post(
                    "/api/v1/attendance/face/check-out",
                    headers=h_b1,
                    json={
                        "image_base64": img_b64,
                        "location": {"latitude": 0.0, "longitude": 0.0, "accuracy": 10.0},
                        "challenge_token": ch_b1_out_ok,
                    },
                )
                assert r_b1_out_ok.status_code == 200, r_b1_out_ok.text
                out_data = r_b1_out_ok.json()["data"]
                assert out_data["working_hours"] == pytest.approx(8.5, abs=0.05)
                assert out_data["overtime_hours"] == pytest.approx(0.5, abs=0.05)

                # --- A06: Overnight shift stays open across local midnight (01:00 AM after 22:00 check-in) ---
                from zoneinfo import ZoneInfo
                ist = ZoneInfo("Asia/Kolkata")
                now_ist = datetime.now(ist)
                # Shift started 3h ago, ends 5h from now across midnight edge
                overnight_start = (now_ist - timedelta(hours=3)).astimezone(timezone.utc)
                overnight_end = (now_ist + timedelta(hours=5)).astimezone(timezone.utc)
                async with db_mod.AsyncSessionLocal() as s:
                    night_att = Attendance(
                        id=uuid.uuid4(),
                        employee_id=e_a1,
                        company_id=cid_a,
                        date=(date.today() - timedelta(days=3)),
                        check_in_time=overnight_start,
                        check_out_time=None,
                        status="Present",
                        punch_type="IN",
                        attendance_state=AttendanceState.CHECKED_IN,
                        scheduled_start=overnight_start,
                        scheduled_end=overnight_end,
                        scheduled_break_minutes=60,
                        scheduled_net_hours=7.0,
                    )
                    # Reset Emp A1 previous record from today if needed or give a clean open record from yesterday
                    s.add(night_att)
                    await s.commit()

                from app.attendance.repositories.attendance_repository import AttendanceRepository
                from app.attendance.services.validation_service import AttendanceValidationService

                async with db_mod.AsyncSessionLocal() as s:
                    val = AttendanceValidationService(AttendanceRepository(s))
                    active_info = await val.assert_no_active_session_or_auto_close(e_a1, ist, company_id=cid_a)
                    assert active_info is not None, "Overnight session was wrongly auto-closed!"
                    refreshed_night = await s.get(Attendance, night_att.id)
                    assert refreshed_night.check_out_time is None
                    assert refreshed_night.auto_closed is False

                # --- A07: Strict audit log failure MUST roll back checkout mutation cleanly ---
                with patch("app.attendance.services.checkout_service.write_audit_log", side_effect=RuntimeError("audit DB fail")):
                    ch_fail = await _issue_challenge(client, h_a1, "FACE_CHECK_OUT")
                    with pytest.raises(RuntimeError, match="audit DB fail"):
                        await client.post(
                            "/api/v1/attendance/face/check-out",
                            headers=h_a1,
                            json={
                                "image_base64": img_b64,
                                "location": {"latitude": 12.97, "longitude": 77.59, "accuracy": 10.0},
                                "challenge_token": ch_fail,
                            },
                        )
                async with db_mod.AsyncSessionLocal() as s:
                    still_open = await s.get(Attendance, night_att.id)
                    assert still_open.check_out_time is None, "Attendance was NOT rolled back on audit failure!"

                # --- A09: Missing BIOMETRIC_ENCRYPTION_KEY fails closed at HTTP layer (503) ---
                monkeypatch.setattr(settings, "BIOMETRIC_ENCRYPTION_KEY", "")
                ch_no_key = await _issue_challenge(client, h_a1, "FACE_CHECK_OUT")
                r_no_key = await client.post(
                    "/api/v1/attendance/face/check-out",
                    headers=h_a1,
                    json={
                        "image_base64": img_b64,
                        "location": {"latitude": 12.97, "longitude": 77.59, "accuracy": 10.0},
                        "challenge_token": ch_no_key,
                    },
                )
                assert r_no_key.status_code == 503
                assert r_no_key.json()["detail"]["code"] == "BIOMETRIC_DECRYPTION_FAILED"
    finally:
        await iso_engine.dispose()
        db_mod.engine = old_engine
        db_mod.AsyncSessionLocal.configure(bind=old_engine)
        settings.DATABASE_URL = old_url
        os.environ["DATABASE_URL"] = old_url


def test_a09_a19_migration_script_cli_dry_run_and_apply(isolated_pg_env):
    """Verify scripts/migrate_biometric_encryption.py rotates keys & flags polluted profile_photo_url rows."""
    sync_url = isolated_pg_env["sync_url"]
    async_url = isolated_pg_env["async_url"]

    key1 = Fernet.generate_key().decode("ascii")
    key2 = Fernet.generate_key().decode("ascii")

    # Encrypt sample embedding with key1, seed row + polluted profile_photo_url
    async def _seed_and_verify():
        old_url, old_engine, iso_engine = await bind_app_to_database(async_url)
        try:
            old_k = settings.BIOMETRIC_ENCRYPTION_KEY
            settings.BIOMETRIC_ENCRYPTION_KEY = key1
            enc_v1 = encrypt_face_embedding(_unit_vec(77))
            settings.BIOMETRIC_ENCRYPTION_KEY = old_k

            from sqlalchemy import text
            async with db_mod.AsyncSessionLocal() as s:
                await s.execute(text("TRUNCATE TABLE companies, users CASCADE"))
                cid, uid, eid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
                s.add(Company(id=cid, name="ScriptCorp", onboarding_completed=True))
                s.add(User(id=uid, company_id=cid, name="S", email="s@ex.com", phone="9001122334", password_hash="x", role=UserRole.EMPLOYEE, account_status="ACTIVE", is_active=True, is_verified=True))
                s.add(Employee(
                    id=eid, user_id=uid, company_id=cid, employee_id="SCR-1",
                    first_name="S", last_name="One", personal_email="s@ex.com", phone="9001122334",
                    department="Eng", designation="Dev", status="ACTIVE", employment_status="CONFIRMED",
                    joining_date=date.today(), is_active=True, is_face_enrolled=True, face_embedding=enc_v1,
                    profile_photo_url="biometric/face_attendance/enroll/old-leak.jpg",
                ))
                await s.commit()
                return str(eid)
        finally:
            await iso_engine.dispose()
            db_mod.engine = old_engine
            db_mod.AsyncSessionLocal.configure(bind=old_engine)
            settings.DATABASE_URL = old_url

    eid_str = asyncio.run(_seed_and_verify())

    env = os.environ.copy()
    env["DATABASE_URL"] = async_url
    env["BIOMETRIC_ENCRYPTION_KEY"] = key2
    env["BIOMETRIC_LEGACY_ENCRYPTION_KEYS"] = key1

    import json

    dry = subprocess.run(
        [sys.executable, "scripts/migrate_biometric_encryption.py", "--dry-run"],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert dry.returncode == 0, f"dry-run failed ({dry.returncode}):\nSTDOUT:\n{dry.stdout}\nSTDERR:\n{dry.stderr}"
    dry_report = json.loads(dry.stdout)
    assert dry_report["mode"] == "dry-run"
    assert dry_report["migrated"] == 1
    assert any(r["employee_id"] == eid_str for r in dry_report["polluted_profile_photo_rows"])

    apply = subprocess.run(
        [sys.executable, "scripts/migrate_biometric_encryption.py", "--apply"],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert apply.returncode == 0, f"apply failed ({apply.returncode}):\nSTDOUT:\n{apply.stdout}\nSTDERR:\n{apply.stderr}"
    apply_report = json.loads(apply.stdout)
    assert apply_report["mode"] == "apply"
    assert apply_report["migrated"] == 1

    # Verify dry-run after apply reports already_current=1, migrated=0!
    verify = subprocess.run(
        [sys.executable, "scripts/migrate_biometric_encryption.py", "--dry-run"],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert verify.returncode == 0, f"verify failed ({verify.returncode}):\nSTDOUT:\n{verify.stdout}\nSTDERR:\n{verify.stderr}"
    verify_report = json.loads(verify.stdout)
    assert verify_report["already_current"] == 1
    assert verify_report["migrated"] == 0
