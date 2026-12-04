"""PostgreSQL 18 real-database migration & concurrency regression tests (A07, A08, A14, A18, A21)."""

from __future__ import annotations

import asyncio
import base64
from datetime import date, datetime, timedelta, timezone
import io
import uuid
from unittest.mock import patch

from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from PIL import Image
import pytest
from sqlalchemy import and_, create_engine, func, inspect, select

import app.attendance.utils.biometric_storage as storage_mod
from app.attendance.models.attendance import Attendance
from app.attendance.models.attendance_security import (
    AttendanceIdempotencyRecord,
    AttendanceVerificationChallenge,
)
from app.attendance.services.face_service import FaceRecognitionService
from app.core.config import settings
import app.db.database as db_mod
from app.main import create_app
from app.models.audit_log import AuditLog
from app.models.company import Company
from app.models.employee import Employee
from app.models.user import User, UserRole
from app.utils.jwt import create_access_token
from tests.attendance_pg_harness import (
    bind_app_to_database,
    run_alembic,
    start_temp_postgres18,
    stop_temp_postgres18,
)


def _dummy_b64_jpg() -> str:
    img = Image.new("RGB", (120, 120), color=(210, 145, 110))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def _unit_vec(seed: int) -> list[float]:
    import numpy as np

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


@pytest.fixture
def isolated_pg18_cluster():
    """Spin up a completely isolated temporary PostgreSQL 18 cluster per test module run."""
    cluster = start_temp_postgres18()
    try:
        yield cluster
    finally:
        stop_temp_postgres18(cluster)


def test_alembic_single_head_and_upgrade_downgrade_roundtrip(isolated_pg18_cluster):
    """Verify Alembic upgrades cleanly to 20261204150000, downgrades cleanly to 20261204140000, and re-upgrades."""
    sync_url = isolated_pg18_cluster["sync_url"]

    heads_proc = run_alembic(["heads"], sync_url)
    head_lines = [line.strip() for line in heads_proc.stdout.splitlines() if line.strip()]
    assert len(head_lines) == 1, f"Expected single Alembic head, got: {head_lines}"
    assert "20261204150000" in head_lines[0]

    # 1. Upgrade from empty DB to head
    run_alembic(["upgrade", "head"], sync_url)
    eng = create_engine(sync_url)
    try:
        insp = inspect(eng)
        att_cols = {c["name"] for c in insp.get_columns("attendances")}
        assert "scheduled_break_minutes" in att_cols
        assert "scheduled_net_hours" in att_cols

        tables = set(insp.get_table_names())
        assert "attendance_verification_challenges" in tables
        assert "attendance_idempotency_records" in tables

        chal_uqs = {c["name"] for c in insp.get_unique_constraints("attendance_verification_challenges")}
        assert "uq_att_challenge_token_hash" in chal_uqs
        idemp_uqs = {c["name"] for c in insp.get_unique_constraints("attendance_idempotency_records")}
        assert "uq_att_idempotency_scope_key" in idemp_uqs
    finally:
        eng.dispose()

    # 2. Downgrade -1 cleanly removes new artifacts
    run_alembic(["downgrade", "20261204140000"], sync_url)
    eng = create_engine(sync_url)
    try:
        insp = inspect(eng)
        att_cols = {c["name"] for c in insp.get_columns("attendances")}
        assert "scheduled_break_minutes" not in att_cols
        assert "scheduled_net_hours" not in att_cols
        tables = set(insp.get_table_names())
        assert "attendance_verification_challenges" not in tables
        assert "attendance_idempotency_records" not in tables
    finally:
        eng.dispose()

    # 3. Re-upgrade to head cleanly
    run_alembic(["upgrade", "head"], sync_url)


@pytest.mark.asyncio
async def test_pg_concurrency_idempotency_and_challenge_guarantees(isolated_pg18_cluster):
    """Exercise real multi-connection PostgreSQL concurrency races, locking, idempotency, and audit transactions."""
    sync_url = isolated_pg18_cluster["sync_url"]
    async_url = isolated_pg18_cluster["async_url"]
    run_alembic(["upgrade", "head"], sync_url)

    old_key = settings.BIOMETRIC_ENCRYPTION_KEY
    old_req = settings.FACE_LIVENESS_REQUIRED
    test_fernet_key = Fernet.generate_key().decode("ascii")
    settings.BIOMETRIC_ENCRYPTION_KEY = test_fernet_key
    settings.FACE_LIVENESS_REQUIRED = False

    old_url, old_engine, iso_engine = await bind_app_to_database(async_url)
    uploaded_objects: list[str] = []
    deleted_objects: list[str] = []

    async def _fake_save_b64(image_base64: str, prefix: str = "face", metadata=None):
        key = f"biometric/face_attendance/{prefix}/{uuid.uuid4().hex}.jpg"
        uploaded_objects.append(key)
        return {"object_key": key, "bucket": "test-bucket"}

    async def _fake_delete(object_key: str) -> bool:
        deleted_objects.append(object_key)
        return True

    try:
        app = create_app()
        transport = ASGITransport(app=app)
        vec = _unit_vec(7)
        bad_vec = _unit_vec(99)
        img_b64 = _dummy_b64_jpg()

        with (
            patch.object(storage_mod.BiometricStorage, "upload_base64", side_effect=_fake_save_b64),
            patch.object(storage_mod.BiometricStorage, "delete_object", side_effect=_fake_delete),
            patch.object(storage_mod.BiometricStorage, "generate_presigned_url", side_effect=lambda self_or_key, *a, **kw: f"https://signed.local/{a[0] if a else self_or_key}"),
            patch.object(FaceRecognitionService, "extract_face_embedding", return_value=(vec, 0.92)),
        ):
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                # --- Seed Tenant + Employees ---
                async with db_mod.AsyncSessionLocal() as s:
                    cid = uuid.uuid4()
                    s.add(Company(id=cid, name="PG Concurrency Corp", onboarding_completed=True, hr_settings={"attendance": {"geofence_mode": "disabled"}}))

                    # Employee 1: starts UNENROLLED for concurrent enrollment race + check-in idempotency + checkout race
                    u1, e1 = uuid.uuid4(), uuid.uuid4()
                    s.add(User(
                        id=u1, company_id=cid, name="Emp One", email=f"e1_{u1.hex[:6]}@ex.com",
                        phone=f"91{u1.int % 100000000:08d}", password_hash="x", role=UserRole.EMPLOYEE,
                        account_status="ACTIVE", is_active=True, is_verified=True,
                    ))
                    s.add(Employee(
                        id=e1, user_id=u1, company_id=cid, employee_id=f"E1-{u1.hex[:5]}",
                        first_name="Emp", last_name="One", personal_email=f"e1_{u1.hex[:6]}@ex.com",
                        phone=f"91{u1.int % 100000000:08d}", department="Eng", designation="Dev",
                        status="ACTIVE", employment_status="CONFIRMED", joining_date=date.today() - timedelta(days=30),
                        is_active=True, is_face_enrolled=False, face_embedding=None,
                    ))

                    # Employee 2: pre-enrolled for challenge burn & concurrent check-in race
                    u2, e2 = uuid.uuid4(), uuid.uuid4()
                    s.add(User(
                        id=u2, company_id=cid, name="Emp Two", email=f"e2_{u2.hex[:6]}@ex.com",
                        phone=f"92{u2.int % 100000000:08d}", password_hash="x", role=UserRole.EMPLOYEE,
                        account_status="ACTIVE", is_active=True, is_verified=True,
                    ))
                    s.add(Employee(
                        id=e2, user_id=u2, company_id=cid, employee_id=f"E2-{u2.hex[:5]}",
                        first_name="Emp", last_name="Two", personal_email=f"e2_{u2.hex[:6]}@ex.com",
                        phone=f"92{u2.int % 100000000:08d}", department="Eng", designation="Dev",
                        status="ACTIVE", employment_status="CONFIRMED", joining_date=date.today() - timedelta(days=30),
                        is_active=True, is_face_enrolled=False, face_embedding=None,
                    ))
                    await s.commit()

                h1 = {"Authorization": f"Bearer {create_access_token(user_id=u1, role='employee', company_id=cid, email='e1@ex.com')}"}
                h2 = {"Authorization": f"Bearer {create_access_token(user_id=u2, role='employee', company_id=cid, email='e2@ex.com')}"}

                # 1. A08 Concurrent double face-enroll race -> exactly 1 succeeds (200), 1 gets 409 ALREADY_ENROLLED
                enr_c1, enr_c2 = await asyncio.gather(
                    _issue_challenge(client, h1, "FACE_ENROLL"),
                    _issue_challenge(client, h1, "FACE_ENROLL"),
                )
                r_enr1, r_enr2 = await asyncio.gather(
                    client.post("/api/v1/attendance/face-enroll", headers=h1, json={"image_base64": img_b64, "challenge_token": enr_c1}),
                    client.post("/api/v1/attendance/face-enroll", headers=h1, json={"image_base64": img_b64, "challenge_token": enr_c2}),
                )
                assert sorted([r_enr1.status_code, r_enr2.status_code]) == [200, 409], (r_enr1.text, r_enr2.text)

                # Enroll Emp 2 normally
                enr2 = await _issue_challenge(client, h2, "FACE_ENROLL")
                r_e2 = await client.post("/api/v1/attendance/face-enroll", headers=h2, json={"image_base64": img_b64, "challenge_token": enr2})
                assert r_e2.status_code == 200

                # 2. A14 + A21 Failed verification burns challenge & leaves ZERO stuck IN_PROGRESS idempotency rows
                ch_burn = await _issue_challenge(client, h2, "FACE_CHECK_IN")
                bad_key = f"burn-{uuid.uuid4()}"
                with patch.object(FaceRecognitionService, "extract_face_embedding", return_value=(bad_vec, 0.92)):
                    r_bad = await client.post(
                        "/api/v1/attendance/face/check-in",
                        headers={**h2, "Idempotency-Key": bad_key},
                        json={"image_base64": img_b64, "challenge_token": ch_burn},
                    )
                assert r_bad.status_code == 400
                # Reusing same challenge MUST fail 409 CHALLENGE_ALREADY_USED
                r_replay_chal = await client.post(
                    "/api/v1/attendance/face/check-in",
                    headers={**h2, "Idempotency-Key": f"after-{uuid.uuid4()}"},
                    json={"image_base64": img_b64, "challenge_token": ch_burn},
                )
                assert r_replay_chal.status_code == 409
                assert "CHALLENGE_ALREADY_USED" in r_replay_chal.text

                # Verify NO stuck IN_PROGRESS idempotency record for bad_key, and retry with fresh challenge + SAME bad_key works!
                async with db_mod.AsyncSessionLocal() as s:
                    stuck = (await s.execute(
                        select(AttendanceIdempotencyRecord).where(AttendanceIdempotencyRecord.idempotency_key == bad_key)
                    )).scalar_one_or_none()
                    assert stuck is None

                ch_e2_ok = await _issue_challenge(client, h2, "FACE_CHECK_IN")
                r_e2_fixed = await client.post(
                    "/api/v1/attendance/face/check-in",
                    headers={**h2, "Idempotency-Key": bad_key},
                    json={"image_base64": img_b64, "challenge_token": ch_e2_ok},
                )
                assert r_e2_fixed.status_code == 201, r_e2_fixed.text

                # 3. A21 Concurrent duplicate check-in with SAME Idempotency-Key + sequential replay with ALREADY-USED challenge
                idem_in = f"idem-in-{uuid.uuid4()}"
                ch_in_1a = await _issue_challenge(client, h1, "FACE_CHECK_IN")
                ch_in_1b = await _issue_challenge(client, h1, "FACE_CHECK_IN")
                r_in_a, r_in_b = await asyncio.gather(
                    client.post(
                        "/api/v1/attendance/face/check-in",
                        headers={**h1, "Idempotency-Key": idem_in},
                        json={"image_base64": img_b64, "notes": "hello", "challenge_token": ch_in_1a},
                    ),
                    client.post(
                        "/api/v1/attendance/face/check-in",
                        headers={**h1, "Idempotency-Key": idem_in},
                        json={"image_base64": img_b64, "notes": "hello", "challenge_token": ch_in_1b},
                    ),
                )
                assert r_in_a.status_code == 201 and r_in_b.status_code == 201
                assert r_in_a.json()["data"]["id"] == r_in_b.json()["data"]["id"]
                assert (
                    r_in_a.json()["data"].get("idempotent_replay") is True
                    or r_in_b.json()["data"].get("idempotent_replay") is True
                )

                # Sequential replay with the SAME already-used challenge token MUST still succeed cleanly!
                r_in_seq = await client.post(
                    "/api/v1/attendance/face/check-in",
                    headers={**h1, "Idempotency-Key": idem_in},
                    json={"image_base64": img_b64, "notes": "hello", "challenge_token": ch_in_1a},
                )
                assert r_in_seq.status_code == 201
                assert r_in_seq.json()["data"].get("idempotent_replay") is True

                # Same Idempotency-Key with DIFFERENT payload -> 409 IDEMPOTENCY_CONFLICT
                r_conflict = await client.post(
                    "/api/v1/attendance/face/check-in",
                    headers={**h1, "Idempotency-Key": idem_in},
                    json={"image_base64": img_b64, "notes": "changed payload!", "challenge_token": ch_in_1a},
                )
                assert r_conflict.status_code == 409
                assert "IDEMPOTENCY_CONFLICT" in r_conflict.text

                # 4. A07 Concurrent double check-out race -> exactly 1 succeeds (200), second rejected cleanly (400 NO_ACTIVE_CHECKIN)
                ch_out_a, ch_out_b = await asyncio.gather(
                    _issue_challenge(client, h1, "FACE_CHECK_OUT"),
                    _issue_challenge(client, h1, "FACE_CHECK_OUT"),
                )
                idem_out_a, idem_out_b = f"out-a-{uuid.uuid4()}", f"out-b-{uuid.uuid4()}"
                r_out_a, r_out_b = await asyncio.gather(
                    client.post(
                        "/api/v1/attendance/face/check-out",
                        headers={**h1, "Idempotency-Key": idem_out_a},
                        json={"image_base64": img_b64, "challenge_token": ch_out_a},
                    ),
                    client.post(
                        "/api/v1/attendance/face/check-out",
                        headers={**h1, "Idempotency-Key": idem_out_b},
                        json={"image_base64": img_b64, "challenge_token": ch_out_b},
                    ),
                )
                statuses = sorted([r_out_a.status_code, r_out_b.status_code])
                assert statuses[0] == 200 and statuses[1] in (400, 409), (r_out_a.text, r_out_b.text)
                winner_resp, winner_key, winner_ch = (
                    (r_out_a, idem_out_a, ch_out_a) if r_out_a.status_code == 200 else (r_out_b, idem_out_b, ch_out_b)
                )

                # Idempotent retry AFTER checkout already closed MUST replay 200 instead of 400 NO_ACTIVE_CHECKIN!
                r_out_replay = await client.post(
                    "/api/v1/attendance/face/check-out",
                    headers={**h1, "Idempotency-Key": winner_key},
                    json={"image_base64": img_b64, "challenge_token": winner_ch},
                )
                assert r_out_replay.status_code == 200
                assert r_out_replay.json()["data"].get("idempotent_replay") is True
                assert r_out_replay.json()["data"]["id"] == winner_resp.json()["data"]["id"]

                # Verify single FACE_CHECK_IN and single FACE_CHECK_OUT audit log for Emp 1!
                async with db_mod.AsyncSessionLocal() as s:
                    in_audits = (await s.execute(
                        select(func.count(AuditLog.id)).where(
                            and_(AuditLog.user_id == u1, AuditLog.action == "FACE_CHECK_IN")
                        )
                    )).scalar_one()
                    out_audits = (await s.execute(
                        select(func.count(AuditLog.id)).where(
                            and_(AuditLog.user_id == u1, AuditLog.action == "FACE_CHECK_OUT")
                        )
                    )).scalar_one()
                    assert in_audits == 1
                    assert out_audits == 1
    finally:
        await iso_engine.dispose()
        db_mod.engine = old_engine
        db_mod.AsyncSessionLocal.configure(bind=old_engine)
        settings.DATABASE_URL = old_url
        os.environ["DATABASE_URL"] = old_url
        settings.BIOMETRIC_ENCRYPTION_KEY = old_key
        settings.FACE_LIVENESS_REQUIRED = old_req
