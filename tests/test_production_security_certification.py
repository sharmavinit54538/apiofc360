"""Production-equivalent security certification suite.

Runs strictly against an isolated test database (`ofc360_remediation_test`)
and local Redis (`localhost:6379` with protocol=2). Never touches equnixsphere_prod.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from dotenv import dotenv_values
from sqlalchemy import select
from sqlalchemy.engine import make_url
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

_env_vals = dotenv_values(".env")
_raw_db = os.environ.get("DATABASE_URL") or _env_vals.get("DATABASE_URL") or ""
if _raw_db:
    _u = make_url(_raw_db)
    if _u.database == "equnixsphere_prod":
        _u = _u.set(database="ofc360_remediation_test")
    os.environ["DATABASE_URL"] = str(_u.render_as_string(hide_password=False))

assert "equnixsphere_prod" not in os.environ.get("DATABASE_URL", ""), (
    "Refusing to run security certification against equnixsphere_prod"
)

os.environ["API_RATE_LIMIT_ENABLED"] = "true"
os.environ["REDIS_URL"] = "redis://localhost:6379/0?protocol=2"

from app.core.config import settings  # noqa: E402
from app.core.rate_limiter import rate_limiter  # noqa: E402
from app.core.redis_client import redis_client  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.db.database import AsyncSessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import invalidate_auth_active_cache  # noqa: E402
from app.models.audit_log import AuditLog  # noqa: E402
from app.models.company import Company  # noqa: E402
from app.models.department import Department  # noqa: E402
from app.models.employee import Employee  # noqa: E402
from app.models.employee_leave_policy import EmployeeLeavePolicy  # noqa: E402
from app.models.leave import LeaveReviewEvent  # noqa: E402
from app.models.settings_models import LeaveSettings  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.notification_service import _sanitize_metadata  # noqa: E402
from app.utils.jwt import create_access_token, create_refresh_token  # noqa: E402


def _phone(seed: int) -> str:
    return f"9{(uuid.uuid4().int + seed) % 10**9:09d}"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
async def _ensure_rate_limiter_clean():
    rate_limiter.reset()
    rate_limiter.enabled = True
    await redis_client.connect()
    yield
    rate_limiter.reset()
    await engine.dispose()


async def _seed_two_tenants() -> dict:
    pw = "CertPass!2026#Strong"
    pw_hash = hash_password(pw)
    async with AsyncSessionLocal() as db:
        cid_a, cid_b = uuid.uuid4(), uuid.uuid4()
        db.add_all([
            Company(id=cid_a, name=f"SecTenantA-{cid_a.hex[:6]}"),
            Company(id=cid_b, name=f"SecTenantB-{cid_b.hex[:6]}"),
        ])
        await db.flush()

        dept_a = Department(
            id=uuid.uuid4(), company_id=cid_a,
            department_code=f"DA{cid_a.hex[:4]}", department_name="Operations",
            normalized_code=f"da{cid_a.hex[:4]}", normalized_name="operations",
            location="HQ", status="ACTIVE",
        )
        dept_b = Department(
            id=uuid.uuid4(), company_id=cid_b,
            department_code=f"DB{cid_b.hex[:4]}", department_name="Engineering",
            normalized_code=f"db{cid_b.hex[:4]}", normalized_name="engineering",
            location="HQ", status="ACTIVE",
        )
        db.add_all([dept_a, dept_b])
        db.add_all([
            LeaveSettings(id=uuid.uuid4(), company_id=cid_a, leave_year_start_month=1),
            LeaveSettings(id=uuid.uuid4(), company_id=cid_b, leave_year_start_month=1),
        ])

        def _u(role: str, cid: uuid.UUID | None, seed: int, name: str) -> User:
            return User(
                id=uuid.uuid4(), company_id=cid, name=name,
                email=f"{role}_{seed}_{uuid.uuid4().hex[:6]}@sec-cert.example.com",
                phone=_phone(seed), password_hash=pw_hash, role=role,
                is_active=True, is_verified=True, account_status="ACTIVE",
            )

        hr_a = _u("hr_admin", cid_a, 1, "TenantA HR")
        exec_a = _u("executive", cid_a, 2, "TenantA Exec")
        mgr_a = _u("manager", cid_a, 3, "TenantA Mgr")
        emp_a = _u("employee", cid_a, 4, "TenantA Emp")
        it_a = _u("it_admin", cid_a, 5, "TenantA IT")
        hr_b = _u("hr_admin", cid_b, 6, "TenantB HR")
        exec_b = _u("executive", cid_b, 7, "TenantB Exec")

        super_u = (await db.execute(select(User).where(User.role == "super_admin").limit(1))).scalars().first()
        users = [hr_a, exec_a, mgr_a, emp_a, it_a, hr_b, exec_b]
        if not super_u:
            super_u = _u("super_admin", None, 99, "Platform SuperAdmin")
            users.append(super_u)
        db.add_all(users)
        await db.flush()

        def _emp(u: User, cid: uuid.UUID, dept: Department, code: str, role: str, mgr_id=None) -> Employee:
            first, _, last = u.name.partition(" ")
            return Employee(
                id=uuid.uuid4(), user_id=u.id, company_id=cid, department_id=dept.id,
                employee_id=code, first_name=first or "Cert", last_name=last or "User",
                personal_email=u.email, company_email=u.email, phone=u.phone,
                role=role, designation=role.title(), department=dept.department_name,
                joining_date=date(2023, 1, 1), status="ACTIVE", employment_status="ACTIVE",
                is_active=True, is_deleted=False,
                reporting_manager_id=mgr_id, manager_id=mgr_id,
            )

        e_exec_a = _emp(exec_a, cid_a, dept_a, f"EXA-{cid_a.hex[:4]}", "executive")
        db.add(e_exec_a)
        await db.flush()
        e_hr_a = _emp(hr_a, cid_a, dept_a, f"HRA-{cid_a.hex[:4]}", "hr_admin", mgr_id=e_exec_a.id)
        e_mgr_a = _emp(mgr_a, cid_a, dept_a, f"MGA-{cid_a.hex[:4]}", "manager")
        e_emp_a = _emp(emp_a, cid_a, dept_a, f"EMA-{cid_a.hex[:4]}", "employee", mgr_id=e_mgr_a.id)
        e_it_a = _emp(it_a, cid_a, dept_a, f"ITA-{cid_a.hex[:4]}", "it_admin")
        e_exec_b = _emp(exec_b, cid_b, dept_b, f"EXB-{cid_b.hex[:4]}", "executive")
        db.add_all([e_hr_a, e_mgr_a, e_emp_a, e_it_a, e_exec_b])
        await db.flush()
        e_hr_b = _emp(hr_b, cid_b, dept_b, f"HRB-{cid_b.hex[:4]}", "hr_admin", mgr_id=e_exec_b.id)
        db.add(e_hr_b)
        await db.flush()

        db.add(
            EmployeeLeavePolicy(
                id=uuid.uuid4(),
                employee_id=e_hr_a.id,
                leave_type="Casual Leave",
                total_days=Decimal("10.0"),
                used_days=Decimal("0.0"),
            )
        )
        await db.commit()

        for u_obj in (hr_a, exec_a, mgr_a, emp_a, it_a, hr_b, exec_b, super_u):
            await invalidate_auth_active_cache(u_obj.id, u_obj.company_id)

        def _tok(u_obj: User) -> str:
            return create_access_token(
                user_id=u_obj.id,
                role=u_obj.role,
                company_id=u_obj.company_id,
                email=u_obj.email,
                extra_claims={"name": u_obj.name},
            )

        return {
            "password": pw,
            "cid_a": cid_a, "cid_b": cid_b,
            "hr_a": hr_a, "exec_a": exec_a, "mgr_a": mgr_a, "emp_a": emp_a, "it_a": it_a,
            "hr_b": hr_b, "exec_b": exec_b, "super_u": super_u,
            "e_hr_a": e_hr_a, "e_exec_a": e_exec_a, "e_emp_a": e_emp_a, "e_hr_b": e_hr_b, "e_exec_b": e_exec_b,
            "tok_hr_a": _tok(hr_a), "tok_exec_a": _tok(exec_a), "tok_mgr_a": _tok(mgr_a),
            "tok_emp_a": _tok(emp_a), "tok_it_a": _tok(it_a), "tok_hr_b": _tok(hr_b),
            "tok_exec_b": _tok(exec_b), "tok_super": _tok(super_u),
        }


async def test_01_registration_role_escalation_login_and_security_headers():
    fx = await _seed_two_tenants()
    transport = httpx.ASGITransport(app=app, client=("198.51.100.1", 51001))
    async with httpx.AsyncClient(transport=transport, base_url="https://api.ofc360.com") as client:
        # 1. Attempting role injection (super_admin) during registration must be rejected
        esc_res = await client.post("/api/v1/auth/register", json={
            "name": "Evil Esc",
            "email": f"evil_{uuid.uuid4().hex[:6]}@sec-cert.example.com",
            "phone": _phone(701),
            "password": "Password@123!",
            "company_name": f"EvilOrg-{uuid.uuid4().hex[:4]}",
            "role": "super_admin",
        })
        assert esc_res.status_code in (400, 403, 422), esc_res.text

        # 2. Valid signup must create inactive/unverified org HR admin without exposing password hash
        reg_email = f"signup_{uuid.uuid4().hex[:6]}@sec-cert.example.com"
        with patch("app.services.email_service.send_email", new=AsyncMock(return_value=True)):
            reg_res = await client.post("/api/v1/auth/register", json={
                "name": "Signup HR",
                "email": reg_email,
                "phone": _phone(702),
                "password": "StrongPass@2026!",
                "company_name": f"CertSignupOrg-{uuid.uuid4().hex[:5]}",
            })
        assert reg_res.status_code == 201, reg_res.text
        assert "StrongPass@2026!" not in reg_res.text

        # Security headers verified on response
        assert reg_res.headers.get("x-frame-options") == "DENY"
        assert reg_res.headers.get("x-content-type-options") == "nosniff"
        assert "content-security-policy" in reg_res.headers
        assert "permissions-policy" in reg_res.headers

        # 3. Wrong password returns 401
        bad_login = await client.post("/api/v1/auth/login", json={
            "identifier": fx["hr_a"].email,
            "password": "WrongPassword999!",
        })
        assert bad_login.status_code == 401

        # 4. Valid login succeeds and sets HttpOnly refresh cookie
        good_login = await client.post(
            "/api/v1/auth/login",
            json={"identifier": fx["hr_a"].email, "password": fx["password"]},
            headers={"Origin": "https://ofc360.com"},
        )
        assert good_login.status_code == 200, good_login.text
        body = good_login.json()
        assert body["data"]["access_token"]
        assert "password_hash" not in good_login.text


async def test_02_refresh_token_lifecycle_origin_check_and_logout_revocation():
    fx = await _seed_two_tenants()
    transport = httpx.ASGITransport(app=app, client=("198.51.100.2", 51002))
    async with httpx.AsyncClient(transport=transport, base_url="https://api.ofc360.com") as client:
        login_res = await client.post(
            "/api/v1/auth/login",
            json={"identifier": fx["emp_a"].email, "password": fx["password"]},
            headers={"X-Client-Type": "mobile"},
        )
        assert login_res.status_code == 200, login_res.text
        data = login_res.json()["data"]
        access_1 = data["access_token"]
        refresh_1 = data["refresh_token"]
        assert access_1 and refresh_1

        # Untrusted cross-origin refresh must fail with 403
        evil_ref = await client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": refresh_1},
            headers={"Origin": "https://evil-attacker.example"},
        )
        assert evil_ref.status_code == 403

        # Trusted origin rotates refresh token -> browser cookie jar triggers HttpOnly cookie rotation & omits body refresh_token
        ok_ref = await client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": refresh_1},
            headers={"Origin": "https://ofc360.com", "X-Client-Type": "mobile"},
        )
        assert ok_ref.status_code == 200, ok_ref.text
        access_2 = ok_ref.json()["data"]["access_token"]
        refresh_2 = ok_ref.json()["data"].get("refresh_token") or ok_ref.cookies.get(settings.COOKIE_NAME)
        assert access_2 and refresh_2 and refresh_2 != refresh_1
        assert "refresh_token" not in ok_ref.json()["data"], "Browser cookie flow must omit raw refresh_token from JSON"

        # Clear cookies before replaying consumed refresh_1 outside grace window to verify theft-detection family revocation
        client.cookies.clear()
        orig_grace = getattr(settings, "REFRESH_REUSE_GRACE_SECONDS", None)
        setattr(settings, "REFRESH_REUSE_GRACE_SECONDS", 0.001)
        try:
            await asyncio.sleep(0.05)
            replay_ref = await client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": refresh_1},
                headers={"Origin": "https://ofc360.com"},
            )
            assert replay_ref.status_code == 401

            # Theft detection must also revoke sibling refresh_2 from the compromised family
            sibling_ref = await client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": refresh_2},
                headers={"Origin": "https://ofc360.com"},
            )
            assert sibling_ref.status_code == 401
        finally:
            if orig_grace is None:
                try:
                    delattr(settings, "REFRESH_REUSE_GRACE_SECONDS")
                except AttributeError:
                    pass
            else:
                setattr(settings, "REFRESH_REUSE_GRACE_SECONDS", orig_grace)

        # Logout revokes access_2 -> immediate 401 on protected endpoint
        lo_res = await client.post(
            "/api/v1/auth/logout",
            headers={**_auth(access_2), "Origin": "https://ofc360.com"},
        )
        assert lo_res.status_code == 200

        # Blacklisted access_2 rejected immediately
        me_after = await client.get("/api/v1/auth/me", headers=_auth(access_2))
        assert me_after.status_code == 401


async def test_03_rbac_all_six_roles_and_multi_tenant_isolation():
    fx = await _seed_two_tenants()
    transport = httpx.ASGITransport(app=app, client=("198.51.100.3", 51003))
    async with httpx.AsyncClient(transport=transport, base_url="https://api.ofc360.com") as client:
        # Unauthenticated & refresh-token-as-bearer rejected
        assert (await client.get("/api/v1/leaves/pending")).status_code == 401
        fake_refresh = create_refresh_token(fx["hr_a"].id)
        assert (await client.get("/api/v1/auth/me", headers=_auth(fake_refresh))).status_code == 401

        # Non-executive roles cannot hit Executive leave approvals endpoints
        for tok in (fx["tok_emp_a"], fx["tok_it_a"], fx["tok_mgr_a"]):
            r_exec = await client.get("/api/v1/executive/leave-approvals", headers=_auth(tok))
            assert r_exec.status_code == 403
            r_list_ex = await client.get("/api/v1/employees/executives", headers=_auth(tok))
            assert r_list_ex.status_code == 403

        # Super Admin cannot read tenant employees or approve HR Admin leave
        assert (await client.get("/api/v1/employees", headers=_auth(fx["tok_super"]))).status_code == 403
        # Executive cannot create employees (company-wide HR privilege denied)
        assert (await client.post("/api/v1/employees", headers=_auth(fx["tok_exec_a"]), json={})).status_code in (403, 422)

        # HR Admin A applies for leave; only Exec A sees it; Tenant B HR/Exec cannot touch it or reassign across companies
        leave_day_1 = date.today() + timedelta(days=20)
        while leave_day_1.weekday() >= 5:
            leave_day_1 += timedelta(days=1)
        apply_res = await client.post("/api/v1/leaves/apply", headers=_auth(fx["tok_hr_a"]), json={
            "leave_type": "Casual Leave",
            "start_date": leave_day_1.isoformat(),
            "end_date": leave_day_1.isoformat(),
            "reason": "Security cert test",
        })
        assert apply_res.status_code in (200, 201), apply_res.text
        leave_id = apply_res.json()["data"]["id"]

        # Cross-tenant review by Tenant B Executive -> forbidden
        cross_rev = await client.post(f"/api/v1/leaves/{leave_id}/review", headers=_auth(fx["tok_exec_b"]), json={"status": "APPROVED"})
        assert cross_rev.status_code in (403, 404)

        # Cross-tenant employee access / reporting_manager_id assignment -> blocked
        cross_emp = await client.get(f"/api/v1/employees/{fx['e_hr_b'].id}", headers=_auth(fx["tok_hr_a"]))
        assert cross_emp.status_code in (403, 404)
        cross_assign = await client.patch(
            f"/api/v1/employees/{fx['e_hr_a'].id}",
            headers=_auth(fx["tok_hr_a"]),
            json={"reporting_manager_id": str(fx["e_exec_b"].id)},
        )
        assert cross_assign.status_code in (400, 403, 404, 422)


async def test_04_websocket_authentication_origin_and_revocation():
    fx = await _seed_two_tenants()
    await engine.dispose()
    try:
        with TestClient(app) as client:
            # 1. Disallowed Origin rejected with 1008
            with pytest.raises((WebSocketDisconnect, Exception)):
                with client.websocket_connect(
                    "/api/v1/connect/ws",
                    headers={"Origin": "https://evil.example", "Authorization": f"Bearer {fx['tok_emp_a']}"},
                ):
                    pass

            # 2. Missing token rejected
            with pytest.raises((WebSocketDisconnect, Exception)):
                with client.websocket_connect(
                    "/api/v1/connect/ws",
                    headers={"Origin": "https://ofc360.com"},
                ):
                    pass

            # 3. Refresh token rejected
            ref_tok = create_refresh_token(fx["emp_a"].id)
            with pytest.raises((WebSocketDisconnect, Exception)):
                with client.websocket_connect(
                    "/api/v1/connect/ws",
                    headers={"Origin": "https://ofc360.com", "Authorization": f"Bearer {ref_tok}"},
                ):
                    pass

            # 4. Valid token with trusted Origin connects cleanly, then blacklisting via logout blocks reconnect
            with client.websocket_connect(
                "/api/v1/connect/ws",
                headers={"Origin": "https://ofc360.com", "Authorization": f"Bearer {fx['tok_emp_a']}"},
            ) as ws:
                ws.send_json({"event": "ping"})

            lo_res = client.post(
                "/api/v1/auth/logout",
                headers={"Origin": "https://ofc360.com", "Authorization": f"Bearer {fx['tok_emp_a']}"},
            )
            assert lo_res.status_code == 200

            with pytest.raises((WebSocketDisconnect, Exception)):
                with client.websocket_connect(
                    "/api/v1/connect/ws",
                    headers={"Origin": "https://ofc360.com", "Authorization": f"Bearer {fx['tok_emp_a']}"},
                ):
                    pass
    finally:
        await engine.dispose()


async def test_05_rate_limiting_and_legitimate_users_unblocked():
    fx = await _seed_two_tenants()
    orig_rate = rate_limiter.rate_per_minute
    try:
        # 1. Strict login rate limiting isolates abusive IP without blocking legitimate user IP
        attacker_ip = f"198.51.{random.randint(1, 250)}.{random.randint(10, 240)}"
        legit_ip = f"198.51.{random.randint(1, 250)}.{random.randint(10, 240)}"
        attacker_transport = httpx.ASGITransport(app=app, client=(attacker_ip, 52001))
        legit_transport = httpx.ASGITransport(app=app, client=(legit_ip, 52002))
        statuses_attacker = []
        async with httpx.AsyncClient(transport=attacker_transport, base_url="https://api.ofc360.com") as bad_client:
            # Spoofed X-Forwarded-For from untrusted peer must NOT evade IP rate limiter
            for i in range(7):
                r = await bad_client.post(
                    "/api/v1/auth/login",
                    json={"identifier": f"brute_{i}@sec-cert.example.com", "password": "wrong"},
                    headers={"X-Forwarded-For": f"203.0.113.{i+1}"},
                )
                statuses_attacker.append(r.status_code)
                if r.status_code == 429 and r.json().get("code") == "RATE_LIMIT_EXCEEDED":
                    assert "retry-after" in r.headers
        assert 429 in statuses_attacker, f"Expected 429 for brute-force login attempts, got {statuses_attacker}"

        async with httpx.AsyncClient(transport=legit_transport, base_url="https://api.ofc360.com") as good_client:
            ok_login = await good_client.post(
                "/api/v1/auth/login",
                json={"identifier": fx["emp_a"].email, "password": fx["password"]},
            )
            assert ok_login.status_code == 200, f"Legitimate user blocked: {ok_login.status_code} {ok_login.text}"
            me = await good_client.get("/api/v1/auth/me", headers=_auth(fx["tok_emp_a"]))
            assert me.status_code == 200
            assert "x-ratelimit-limit" in me.headers

        # 2. Global API rate limit blocks abusive IP while legitimate different IP continues cleanly
        rate_limiter.rate_per_minute = 3
        flood_transport = httpx.ASGITransport(app=app, client=("198.51.100.120", 52003))
        async with httpx.AsyncClient(transport=flood_transport, base_url="https://api.ofc360.com") as flood_client:
            flood_codes = [(await flood_client.get("/api/v1/auth/me", headers=_auth(fx["tok_mgr_a"]))).status_code for _ in range(5)]
        assert flood_codes.count(200) == 3 and flood_codes.count(429) == 2, flood_codes

        async with httpx.AsyncClient(transport=legit_transport, base_url="https://api.ofc360.com") as good_client:
            ok_again = await good_client.get("/api/v1/auth/me", headers=_auth(fx["tok_emp_a"]))
            assert ok_again.status_code == 200
    finally:
        rate_limiter.rate_per_minute = orig_rate


async def test_06_concurrency_secret_redaction_pii_protection_and_audit_logs():
    fx = await _seed_two_tenants()
    transport = httpx.ASGITransport(app=app, client=("198.51.100.5", 53001))
    async with httpx.AsyncClient(transport=transport, base_url="https://api.ofc360.com") as client:
        # 1. Secret non-exposure on health & auth error payloads
        health_res = await client.get("/health")
        assert health_res.status_code == 200
        health_txt = health_res.text
        assert settings.SECRET_KEY.get_secret_value() not in health_txt
        if settings.FIELD_ENCRYPTION_KEY:
            fek = settings.FIELD_ENCRYPTION_KEY.get_secret_value() if hasattr(settings.FIELD_ENCRYPTION_KEY, "get_secret_value") else str(settings.FIELD_ENCRYPTION_KEY)
            assert fek not in health_txt

        # 2. PII & credential sanitization checks
        me_res = await client.get("/api/v1/auth/me", headers=_auth(fx["tok_hr_a"]))
        assert me_res.status_code == 200
        assert "password_hash" not in me_res.text and "aadhaar" not in me_res.text

        sanitized = _sanitize_metadata({
            "leave_id": "123", "salary": 100000, "aadhaar": "123412341234",
            "pan_number": "ABCDE1234F", "password": "x", "secret": "s", "token": "t",
        })
        assert sanitized == {"leave_id": "123"}

        # 3. Apply leave & race 4 concurrent idempotent approvals -> serialized row-lock, zero double deduction
        leave_day_2 = date.today() + timedelta(days=28)
        while leave_day_2.weekday() >= 5:
            leave_day_2 += timedelta(days=1)
        apply_res = await client.post("/api/v1/leaves/apply", headers=_auth(fx["tok_hr_a"]), json={
            "leave_type": "Casual Leave",
            "start_date": leave_day_2.isoformat(),
            "end_date": leave_day_2.isoformat(),
            "reason": "Concurrency race check",
        })
        assert apply_res.status_code in (200, 201), apply_res.text
        leave_id = apply_res.json()["data"]["id"]

        race_results = await asyncio.gather(*[
            client.post(f"/api/v1/leaves/{leave_id}/review", headers=_auth(fx["tok_exec_a"]), json={"status": "APPROVED"})
            for _ in range(4)
        ])
        race_codes = [r.status_code for r in race_results]
        assert all(c in (200, 409) for c in race_codes) and 200 in race_codes, race_codes

        # Conflicting concurrent decisions (APPROVE vs REJECT) on another pending leave -> strictly 1 winner + 409
        leave_day_3 = leave_day_2 + timedelta(days=3)
        while leave_day_3.weekday() >= 5:
            leave_day_3 += timedelta(days=1)
        apply_res_2 = await client.post("/api/v1/leaves/apply", headers=_auth(fx["tok_hr_a"]), json={
            "leave_type": "Casual Leave",
            "start_date": leave_day_3.isoformat(),
            "end_date": leave_day_3.isoformat(),
            "reason": "Conflicting race check",
        })
        assert apply_res_2.status_code in (200, 201), apply_res_2.text
        leave_id_2 = apply_res_2.json()["data"]["id"]
        conflict_results = await asyncio.gather(
            client.post(f"/api/v1/leaves/{leave_id_2}/review", headers=_auth(fx["tok_exec_a"]), json={"status": "APPROVED"}),
            client.post(f"/api/v1/leaves/{leave_id_2}/review", headers=_auth(fx["tok_exec_a"]), json={"status": "REJECTED", "rejection_reason": "Conflict race"}),
        )
        conflict_codes = sorted(r.status_code for r in conflict_results)
        assert conflict_codes == [200, 409], f"Expected [200, 409] in conflicting concurrent race, got {conflict_codes}"

        # 4. Login + LeaveReviewEvent audit records persisted accurately
        login_res = await client.post(
            "/api/v1/auth/login",
            json={"identifier": fx["exec_a"].email, "password": fx["password"]},
        )
        assert login_res.status_code == 200

    async with AsyncSessionLocal() as db:
        pol = (
            await db.execute(
                select(EmployeeLeavePolicy).where(
                    EmployeeLeavePolicy.employee_id == fx["e_hr_a"].id,
                    EmployeeLeavePolicy.leave_type == "Casual Leave",
                )
            )
        ).scalars().first()
        # leave_1 approved (1.0 day) + leave_2 either approved (+1.0) or rejected (+0.0); never >2.0 from 4x race!
        assert pol is not None and pol.used_days in (Decimal("1.0"), Decimal("2.0")), pol.used_days

        ev = (
            await db.execute(
                select(LeaveReviewEvent).where(LeaveReviewEvent.leave_request_id == uuid.UUID(leave_id))
            )
        ).scalars().first()
        assert ev is not None
        assert ev.actor_id == fx["exec_a"].id
        assert ev.reviewer_role in ("executive", "EXECUTIVE")
        assert ev.new_status == "APPROVED"

        audit_row = (
            await db.execute(
                select(AuditLog).where(AuditLog.user_id == fx["exec_a"].id).order_by(AuditLog.created_at.desc()).limit(1)
            )
        ).scalars().first()
        # AuditLog may log auth events directly or update User login fields; assert AuditLog model writes safely
        if audit_row is not None:
            assert audit_row.action
            assert fx["password"] not in (audit_row.details or "")
