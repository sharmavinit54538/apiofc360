"""Real PostgreSQL integration & regression tests for P0/P1 Leave & Connect WebSocket remediation."""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from dotenv import dotenv_values
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from starlette.testclient import TestClient

# Ensure test database is selected before app.db.database binds engine
_env_vals = dotenv_values(".env")
if "DATABASE_URL" not in os.environ and _env_vals.get("DATABASE_URL"):
    _u = make_url(_env_vals["DATABASE_URL"])
    if _u.database == "equnixsphere_prod":
        _u = _u.set(database="ofc360_remediation_test")
    os.environ["DATABASE_URL"] = str(_u.render_as_string(hide_password=False))

from app.attendance.models.attendance import Attendance, AttendanceState  # noqa: E402
from app.core.exceptions import ConflictException  # noqa: E402
from app.db.database import AsyncSessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import invalidate_auth_active_cache  # noqa: E402
from app.models.company import Company  # noqa: E402
from app.models.connect import ConnectChannel, ConnectChannelMember  # noqa: E402
from app.models.department import Department  # noqa: E402
from app.models.employee import Employee  # noqa: E402
from app.models.employee_leave_policy import EmployeeLeavePolicy  # noqa: E402
from app.models.leave import LeaveBalanceTransaction, LeaveRequest, LeaveReviewEvent  # noqa: E402
from app.models.leave_balance import LeaveBalance  # noqa: E402
from app.models.leave_policy_assignment import LeavePolicyAssignmentRule  # noqa: E402
from app.models.manager import Manager  # noqa: E402
from app.models.notification import UserNotification  # noqa: E402
from app.models.onboarding import LeavePolicy  # noqa: E402
from app.models.settings_models import LeaveSettings  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.connect_ws_manager import compute_reconnect_backoff_seconds  # noqa: E402
from app.services.notification_service import serialize_notification  # noqa: E402
from app.utils.jwt import create_access_token  # noqa: E402


async def _create_tenant_fixture(*, manager_can_approve: bool = True) -> dict:
    """Create isolated company, HR admin, manager, and employee with leave policy on PostgreSQL."""
    async with AsyncSessionLocal() as db:
        cid = uuid.uuid4()
        comp = Company(id=cid, name=f"RemTest-{cid.hex[:8]}")
        db.add(comp)
        await db.flush()

        dept = Department(
            id=uuid.uuid4(),
            company_id=cid,
            department_code=f"D{cid.hex[:5].upper()}",
            department_name="Engineering",
            normalized_code=f"d{cid.hex[:5]}",
            normalized_name="engineering",
            location="HQ",
            status="ACTIVE",
        )
        db.add(dept)
        db.add(
            LeaveSettings(
                id=uuid.uuid4(),
                company_id=cid,
                leave_year_start_month=1,
                carry_forward_enabled=True,
                carry_forward_limit=5,
                allow_negative_balance=False,
            )
        )

        def _phone(seed: int) -> str:
            return f"9{(uuid.uuid4().int + seed) % 10**9:09d}"

        hr_u1 = User(
            id=uuid.uuid4(),
            company_id=cid,
            name="HR Admin One",
            email=f"hr1_{cid.hex[:8]}@test.local",
            phone=_phone(1),
            password_hash="x",
            role="hr_admin",
            is_active=True,
            is_verified=True,
            account_status="ACTIVE",
        )
        hr_u2 = User(
            id=uuid.uuid4(),
            company_id=cid,
            name="HR Admin Two",
            email=f"hr2_{cid.hex[:8]}@test.local",
            phone=_phone(2),
            password_hash="x",
            role="hr_admin",
            is_active=True,
            is_verified=True,
            account_status="ACTIVE",
        )
        mgr_u = User(
            id=uuid.uuid4(),
            company_id=cid,
            name="Manager One",
            email=f"mgr_{cid.hex[:8]}@test.local",
            phone=_phone(3),
            password_hash="x",
            role="manager",
            is_active=True,
            is_verified=True,
            account_status="ACTIVE",
        )
        emp_u = User(
            id=uuid.uuid4(),
            company_id=cid,
            name="Employee One",
            email=f"emp_{cid.hex[:8]}@test.local",
            phone=_phone(4),
            password_hash="x",
            role="employee",
            is_active=True,
            is_verified=True,
            account_status="ACTIVE",
        )
        other_emp_u = User(
            id=uuid.uuid4(),
            company_id=cid,
            name="Other Employee",
            email=f"other_{cid.hex[:8]}@test.local",
            phone=_phone(5),
            password_hash="x",
            role="employee",
            is_active=True,
            is_verified=True,
            account_status="ACTIVE",
        )
        db.add_all([hr_u1, hr_u2, mgr_u, emp_u, other_emp_u])
        await db.flush()

        mgr_emp = Employee(
            id=uuid.uuid4(),
            user_id=mgr_u.id,
            company_id=cid,
            employee_id=f"MGR{cid.hex[:5].upper()}",
            first_name="Manager",
            last_name="One",
            personal_email=mgr_u.email,
            phone=mgr_u.phone,
            department="Engineering",
            department_id=dept.id,
            designation="Eng Manager",
            joining_date=date(2023, 1, 1),
            status="ACTIVE",
            is_active=True,
        )
        db.add(mgr_emp)
        await db.flush()

        mgr_profile = Manager(
            id=uuid.uuid4(),
            user_id=mgr_u.id,
            company_id=cid,
            manager_id=f"MGRP{cid.hex[:5].upper()}",
            first_name="Manager",
            last_name="One",
            personal_email=mgr_u.email,
            phone=mgr_u.phone,
            department="Engineering",
            department_id=dept.id,
            designation="Eng Manager",
            joining_date=date(2023, 1, 1),
            status="ACTIVE",
            is_active=True,
            can_approve_leave=manager_can_approve,
        )
        db.add(mgr_profile)

        emp = Employee(
            id=uuid.uuid4(),
            user_id=emp_u.id,
            company_id=cid,
            employee_id=f"EMP{cid.hex[:5].upper()}",
            first_name="Alice",
            last_name="Worker",
            personal_email=emp_u.email,
            phone=emp_u.phone,
            department="Engineering",
            department_id=dept.id,
            designation="Engineer",
            reporting_manager_id=mgr_emp.id,
            manager_id=mgr_emp.id,
            joining_date=date(2024, 1, 1),
            status="ACTIVE",
            is_active=True,
        )
        other_emp = Employee(
            id=uuid.uuid4(),
            user_id=other_emp_u.id,
            company_id=cid,
            employee_id=f"OTH{cid.hex[:5].upper()}",
            first_name="Bob",
            last_name="Unassigned",
            personal_email=other_emp_u.email,
            phone=other_emp_u.phone,
            department="Engineering",
            department_id=dept.id,
            designation="Engineer",
            joining_date=date(2024, 1, 1),
            status="ACTIVE",
            is_active=True,
        )
        db.add_all([emp, other_emp])
        await db.flush()

        pol = EmployeeLeavePolicy(
            id=uuid.uuid4(),
            employee_id=emp.id,
            leave_type="Casual Leave",
            total_days=Decimal("12.0"),
            used_days=Decimal("0.0"),
        )
        pol_other = EmployeeLeavePolicy(
            id=uuid.uuid4(),
            employee_id=other_emp.id,
            leave_type="Casual Leave",
            total_days=Decimal("12.0"),
            used_days=Decimal("0.0"),
        )
        pol_mgr = EmployeeLeavePolicy(
            id=uuid.uuid4(),
            employee_id=mgr_emp.id,
            leave_type="Casual Leave",
            total_days=Decimal("12.0"),
            used_days=Decimal("0.0"),
        )
        db.add_all([pol, pol_other, pol_mgr])
        await db.commit()

        await invalidate_auth_active_cache(hr_u1.id, cid)
        await invalidate_auth_active_cache(hr_u2.id, cid)
        await invalidate_auth_active_cache(mgr_u.id, cid)
        await invalidate_auth_active_cache(emp_u.id, cid)

        return {
            "company_id": cid,
            "hr1_id": hr_u1.id,
            "hr2_id": hr_u2.id,
            "mgr_u_id": mgr_u.id,
            "mgr_emp_id": mgr_emp.id,
            "mgr_profile_id": mgr_profile.id,
            "emp_u_id": emp_u.id,
            "emp_id": emp.id,
            "other_emp_u_id": other_emp_u.id,
            "other_emp_id": other_emp.id,
            "hr1_token": create_access_token(hr_u1.id, "hr_admin", cid),
            "hr2_token": create_access_token(hr_u2.id, "hr_admin", cid),
            "mgr_token": create_access_token(mgr_u.id, "manager", cid),
            "emp_token": create_access_token(emp_u.id, "employee", cid),
            "other_emp_token": create_access_token(other_emp_u.id, "employee", cid),
        }


async def _apply_leave(client: httpx.AsyncClient, token: str, start_d: date, end_d: date) -> str:
    resp = await client.post(
        "/api/v1/leaves/apply",
        json={
            "leave_type": "Casual Leave",
            "start_date": start_d.isoformat(),
            "end_date": end_d.isoformat(),
            "reason": "Family personal work leave",
            "duration_type": "FULL_DAY",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]["id"]


@pytest.mark.asyncio
async def test_hr_admin_leave_approval_atomic_and_balance_and_notification():
    fx = await _create_tenant_fixture()
    transport = httpx.ASGITransport(app=app)
    leave_date = date(2027, 4, 5)  # Monday
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        leave_id = await _apply_leave(client, fx["emp_token"], leave_date, leave_date)

        # Verify pending reservation before approval
        bal_before = await client.get("/api/v1/leaves/balances", headers={"Authorization": f"Bearer {fx['emp_token']}"})
        assert bal_before.status_code == 200
        cl_before = next(b for b in bal_before.json()["data"] if b["leave_type"] == "Casual Leave")
        assert cl_before["used_days"] == 0.0
        assert cl_before["pending_days"] == 1.0
        assert cl_before["available_days"] == 11.0

        # Cold auth path for HR Admin (cache explicitly cleared in fixture)
        resp = await client.post(
            f"/api/v1/leaves/{leave_id}/review",
            json={"status": "APPROVED"},
            headers={"Authorization": f"Bearer {fx['hr1_token']}"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["status"] == "APPROVED"
        assert data["reviewed_by_id"] == str(fx["hr1_id"])
        assert data["reviewed_by_name"] == "HR Admin One"
        assert data["employee_name"] == "Alice Worker"

        # Verify balance after approval
        bal_after = await client.get("/api/v1/leaves/balances", headers={"Authorization": f"Bearer {fx['emp_token']}"})
        assert bal_after.status_code == 200
        cl_after = next(b for b in bal_after.json()["data"] if b["leave_type"] == "Casual Leave")
        assert cl_after["used_days"] == 1.0
        assert cl_after["pending_days"] == 0.0
        assert cl_after["remaining_days"] == 11.0
        assert cl_after["available_days"] == 11.0

    # Verify DB ledger, audit event, attendance, and notification integrity
    async with AsyncSessionLocal() as db:
        tx_rows = (
            await db.execute(
                select(LeaveBalanceTransaction).where(LeaveBalanceTransaction.leave_request_id == uuid.UUID(leave_id))
            )
        ).scalars().all()
        assert len(tx_rows) == 1
        assert tx_rows[0].operation == "DEBIT"
        assert Decimal(tx_rows[0].days) == Decimal("1.0")

        ev_rows = (
            await db.execute(select(LeaveReviewEvent).where(LeaveReviewEvent.leave_request_id == uuid.UUID(leave_id)))
        ).scalars().all()
        assert len(ev_rows) == 1
        assert ev_rows[0].outcome == "APPROVED"

        att = (
            await db.execute(select(Attendance).where(Attendance.leave_request_id == uuid.UUID(leave_id)))
        ).scalars().all()
        assert len(att) == 1

        notifs = (
            await db.execute(
                select(UserNotification).where(
                    UserNotification.company_id == fx["company_id"],
                    UserNotification.dedupe_key == f"leave:{leave_id}:approved",
                )
            )
        ).scalars().all()
        assert len(notifs) == 1
        assert notifs[0].recipient_id == fx["emp_u_id"]
        # Ensure serialize_notification does not trigger MissingGreenlet
        serialized = serialize_notification(notifs[0])
        assert serialized["type"] == "leave.approved"


@pytest.mark.asyncio
async def test_hr_admin_leave_rejection_and_balance_restoration():
    fx = await _create_tenant_fixture()
    transport = httpx.ASGITransport(app=app)
    leave_date = date(2027, 4, 12)  # Monday
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        leave_id = await _apply_leave(client, fx["emp_token"], leave_date, leave_date)

        resp = await client.post(
            f"/api/v1/leaves/{leave_id}/review",
            json={"status": "REJECTED", "rejection_reason": "Sprint freeze window"},
            headers={"Authorization": f"Bearer {fx['hr1_token']}"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["status"] == "REJECTED"
        assert data["rejection_reason"] == "Sprint freeze window"
        assert data["reviewed_by_name"] == "HR Admin One"

        bal_after = await client.get("/api/v1/leaves/balances", headers={"Authorization": f"Bearer {fx['emp_token']}"})
        cl_after = next(b for b in bal_after.json()["data"] if b["leave_type"] == "Casual Leave")
        assert cl_after["used_days"] == 0.0
        assert cl_after["pending_days"] == 0.0
        assert cl_after["available_days"] == 12.0

    async with AsyncSessionLocal() as db:
        tx_rows = (
            await db.execute(
                select(LeaveBalanceTransaction).where(LeaveBalanceTransaction.leave_request_id == uuid.UUID(leave_id))
            )
        ).scalars().all()
        assert len(tx_rows) == 0
        ev_rows = (
            await db.execute(select(LeaveReviewEvent).where(LeaveReviewEvent.leave_request_id == uuid.UUID(leave_id)))
        ).scalars().all()
        assert len(ev_rows) == 1
        assert ev_rows[0].outcome == "REJECTED"
        notifs = (
            await db.execute(
                select(UserNotification).where(UserNotification.dedupe_key == f"leave:{leave_id}:rejected")
            )
        ).scalars().all()
        assert len(notifs) == 1


@pytest.mark.asyncio
async def test_manager_approval_permissions_and_scope():
    # Case 1: Manager with can_approve_leave=True can approve direct report, cannot approve non-direct report
    fx_ok = await _create_tenant_fixture(manager_can_approve=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        direct_leave_id = await _apply_leave(client, fx_ok["emp_token"], date(2027, 4, 19), date(2027, 4, 19))
        other_leave_id = await _apply_leave(client, fx_ok["other_emp_token"], date(2027, 4, 20), date(2027, 4, 20))

        r_ok = await client.post(
            f"/api/v1/leaves/{direct_leave_id}/review",
            json={"status": "APPROVED"},
            headers={"Authorization": f"Bearer {fx_ok['mgr_token']}"},
        )
        assert r_ok.status_code == 200, r_ok.text

        r_other = await client.post(
            f"/api/v1/leaves/{other_leave_id}/review",
            json={"status": "APPROVED"},
            headers={"Authorization": f"Bearer {fx_ok['mgr_token']}"},
        )
        assert r_other.status_code == 403

    # Case 2: Manager with can_approve_leave=False is blocked even for direct reports
    fx_denied = await _create_tenant_fixture(manager_can_approve=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        direct_leave_id2 = await _apply_leave(client, fx_denied["emp_token"], date(2027, 4, 21), date(2027, 4, 21))
        r_denied = await client.post(
            f"/api/v1/leaves/{direct_leave_id2}/review",
            json={"status": "APPROVED"},
            headers={"Authorization": f"Bearer {fx_denied['mgr_token']}"},
        )
        assert r_denied.status_code == 403


@pytest.mark.asyncio
async def test_rbac_unauthorized_employee_cross_tenant_and_super_admin():
    fx_a = await _create_tenant_fixture()
    fx_b = await _create_tenant_fixture()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        leave_id = await _apply_leave(client, fx_a["emp_token"], date(2027, 5, 3), date(2027, 5, 3))

        # Unauthorized employee
        r_emp = await client.post(
            f"/api/v1/leaves/{leave_id}/review",
            json={"status": "APPROVED"},
            headers={"Authorization": f"Bearer {fx_a['emp_token']}"},
        )
        assert r_emp.status_code == 403

        # Self-approval prevention (manager applying for own leave cannot approve it)
        mgr_leave_id = await _apply_leave(client, fx_a["mgr_token"], date(2027, 5, 4), date(2027, 5, 4))
        r_self = await client.post(
            f"/api/v1/leaves/{mgr_leave_id}/review",
            json={"status": "APPROVED"},
            headers={"Authorization": f"Bearer {fx_a['mgr_token']}"},
        )
        assert r_self.status_code == 403

        # Cross-tenant HR Admin
        r_cross = await client.post(
            f"/api/v1/leaves/{leave_id}/review",
            json={"status": "APPROVED"},
            headers={"Authorization": f"Bearer {fx_b['hr1_token']}"},
        )
        assert r_cross.status_code == 404

        # Super Admin (both with and without company_id claim)
        async with AsyncSessionLocal() as db:
            sa_user = (await db.execute(select(User).where(User.role == "super_admin").limit(1))).scalars().first()
            if not sa_user:
                sa_user = User(
                    id=uuid.uuid4(),
                    company_id=None,
                    name="Super Admin",
                    email="superadmin@ofc360.com",
                    phone="9000000001",
                    password_hash="x",
                    role="super_admin",
                    is_active=True,
                    is_verified=True,
                    account_status="ACTIVE",
                )
                db.add(sa_user)
                await db.commit()
            sa_id = sa_user.id

        sa_tok_global = create_access_token(sa_id, "super_admin", None)
        sa_tok_scoped = create_access_token(sa_id, "super_admin", fx_a["company_id"])
        r_sa_global = await client.post(
            f"/api/v1/leaves/{leave_id}/review",
            json={"status": "APPROVED"},
            headers={"Authorization": f"Bearer {sa_tok_global}"},
        )
        assert r_sa_global.status_code == 403

        r_sa_scoped = await client.post(
            f"/api/v1/leaves/{leave_id}/review",
            json={"status": "APPROVED"},
            headers={"Authorization": f"Bearer {sa_tok_scoped}"},
        )
        assert r_sa_scoped.status_code in (401, 403)


@pytest.mark.asyncio
async def test_concurrent_and_duplicate_approval_protection():
    fx = await _create_tenant_fixture()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        leave_id = await _apply_leave(client, fx["emp_token"], date(2027, 5, 10), date(2027, 5, 10))

        # Concurrent approvals from two different HR Admins
        r1, r2 = await asyncio.gather(
            client.post(
                f"/api/v1/leaves/{leave_id}/review",
                json={"status": "APPROVED"},
                headers={"Authorization": f"Bearer {fx['hr1_token']}"},
            ),
            client.post(
                f"/api/v1/leaves/{leave_id}/review",
                json={"status": "APPROVED"},
                headers={"Authorization": f"Bearer {fx['hr2_token']}"},
            ),
        )
        statuses = sorted([r1.status_code, r2.status_code])
        assert statuses == [200, 409], f"Unexpected concurrent statuses: {r1.status_code} / {r2.status_code}"

        winner_tok = fx["hr1_token"] if r1.status_code == 200 else fx["hr2_token"]
        # Duplicate identical approval by winning reviewer is idempotent (200) with no double deduction
        r_dup = await client.post(
            f"/api/v1/leaves/{leave_id}/review",
            json={"status": "APPROVED"},
            headers={"Authorization": f"Bearer {winner_tok}"},
        )
        assert r_dup.status_code == 200

        # Conflicting transition (REJECTED after APPROVED) returns 409
        r_flip = await client.post(
            f"/api/v1/leaves/{leave_id}/review",
            json={"status": "REJECTED", "rejection_reason": "Changed mind"},
            headers={"Authorization": f"Bearer {winner_tok}"},
        )
        assert r_flip.status_code == 409

        # Cancel approved future leave restores balance exactly once
        r_cancel = await client.post(
            f"/api/v1/leaves/{leave_id}/cancel",
            headers={"Authorization": f"Bearer {fx['emp_token']}"},
        )
        assert r_cancel.status_code == 200, r_cancel.text

    async with AsyncSessionLocal() as db:
        pol = (
            await db.execute(select(EmployeeLeavePolicy).where(EmployeeLeavePolicy.employee_id == fx["emp_id"]))
        ).scalars().first()
        assert Decimal(pol.used_days) == Decimal("0.0")

        tx_rows = (
            await db.execute(
                select(LeaveBalanceTransaction).where(LeaveBalanceTransaction.leave_request_id == uuid.UUID(leave_id))
            )
        ).scalars().all()
        assert sorted(t.operation for t in tx_rows) == ["DEBIT", "RESTORATION"]

        notifs = (
            await db.execute(
                select(UserNotification).where(UserNotification.dedupe_key == f"leave:{leave_id}:approved")
            )
        ).scalars().all()
        assert len(notifs) == 1


@pytest.mark.asyncio
async def test_transaction_rollback_integrity_on_attendance_conflict():
    fx = await _create_tenant_fixture()
    conflict_date = date(2027, 5, 17)  # Monday
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        leave_id = await _apply_leave(client, fx["emp_token"], conflict_date, conflict_date)

        # Insert a real check-in attendance punch on that day to trigger ATTENDANCE_CONFLICT inside review_leave
        async with AsyncSessionLocal() as db:
            db.add(
                Attendance(
                    id=uuid.uuid4(),
                    employee_id=fx["emp_id"],
                    company_id=fx["company_id"],
                    date=conflict_date,
                    check_in_time=datetime.combine(conflict_date, datetime.min.time(), tzinfo=timezone.utc),
                    working_hours=8.0,
                    punch_type="FACE",
                    status="PRESENT",
                    attendance_state=AttendanceState.CHECKED_OUT,
                    verified=True,
                    punch_verified_by="FACE_MATCH",
                )
            )
            await db.commit()

        resp = await client.post(
            f"/api/v1/leaves/{leave_id}/review",
            json={"status": "APPROVED"},
            headers={"Authorization": f"Bearer {fx['hr1_token']}"},
        )
        assert resp.status_code == 409, resp.text

    # Verify full rollback: leave still PENDING, balance untouched, zero ledger/event/notification rows
    async with AsyncSessionLocal() as db:
        lr = await db.get(LeaveRequest, uuid.UUID(leave_id))
        assert lr.status == "PENDING"
        pol = (
            await db.execute(select(EmployeeLeavePolicy).where(EmployeeLeavePolicy.employee_id == fx["emp_id"]))
        ).scalars().first()
        assert Decimal(pol.used_days) == Decimal("0.0")
        assert (
            await db.execute(
                select(LeaveBalanceTransaction).where(LeaveBalanceTransaction.leave_request_id == uuid.UUID(leave_id))
            )
        ).scalars().all() == []
        assert (
            await db.execute(select(LeaveReviewEvent).where(LeaveReviewEvent.leave_request_id == uuid.UUID(leave_id)))
        ).scalars().all() == []
        assert (
            await db.execute(
                select(UserNotification).where(UserNotification.dedupe_key == f"leave:{leave_id}:approved")
            )
        ).scalars().all() == []


@pytest.mark.asyncio
async def test_websocket_authentication_tenant_isolation_and_backoff():
    fx_a = await _create_tenant_fixture()
    fx_b = await _create_tenant_fixture()

    async with AsyncSessionLocal() as db:
        ch_b = ConnectChannel(
            id=uuid.uuid4(),
            company_id=fx_b["company_id"],
            name=f"priv-b-{uuid.uuid4().hex[:6]}",
            is_private=True,
            created_by=fx_b["hr1_id"],
        )
        db.add(ch_b)
        await db.commit()
        ch_b_id = ch_b.id

    # Verify bounded exponential backoff with jitter produces valid bounded delays
    for attempt in range(12):
        d = compute_reconnect_backoff_seconds(attempt, base=0.5, cap=30.0)
        assert 0.0 <= d <= 30.0

    # Dispose asyncpg pool before/after TestClient because Starlette TestClient uses
    # its own AnyIO portal thread event loop.
    await engine.dispose()
    try:
        with TestClient(app) as sync_client:
            # 1. Missing token -> rejected
            with pytest.raises(Exception):
                with sync_client.websocket_connect("/api/v1/connect/ws"):
                    pass

            # 2. Disallowed origin -> rejected
            with pytest.raises(Exception):
                with sync_client.websocket_connect(
                    "/api/v1/connect/ws",
                    headers={"Authorization": f"Bearer {fx_a['emp_token']}", "Origin": "https://evil.example.com"},
                ):
                    pass

            # 3. Valid Bearer token connects, gets reconnect_policy, handles ping/pong, blocks cross-tenant room
            with sync_client.websocket_connect(
                "/api/v1/connect/ws",
                headers={"Authorization": f"Bearer {fx_a['emp_token']}", "Origin": "https://www.ofc360.com"},
            ) as ws:
                welcome = ws.receive_json()
                assert welcome["event"] == "connection.established"
                assert welcome["reconnect_policy"]["max_delay_ms"] == 30000
                assert welcome["reconnect_policy"]["jitter"] == "full"

                ws.send_json({"event": "ping", "timestamp": 12345})
                pong = ws.receive_json()
                assert pong["event"] == "pong"

                ws.send_json({"event": "join_room", "data": {"room_id": f"channel:{ch_b_id}"}})
                err_frame = ws.receive_json()
                assert err_frame["code"] == "FORBIDDEN_ROOM"

            # 4. Valid Sec-WebSocket-Protocol: bearer, <token>
            with sync_client.websocket_connect(
                "/api/v1/connect/ws",
                subprotocols=["bearer", fx_a["hr1_token"]],
                headers={"Origin": "https://ofc360.com"},
            ) as ws2:
                welcome2 = ws2.receive_json()
                assert welcome2["user_id"] == str(fx_a["hr1_id"])
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_leave_api_concurrent_performance_under_500ms_p95():
    fx = await _create_tenant_fixture()
    # Add 50 leave requests & 4 leave types for realistic concurrent payload
    async with AsyncSessionLocal() as db:
        for lt in ("Sick Leave", "Vacation Leave", "Bereavement Leave"):
            db.add(
                EmployeeLeavePolicy(
                    id=uuid.uuid4(),
                    employee_id=fx["emp_id"],
                    leave_type=lt,
                    total_days=Decimal("10.0"),
                    used_days=Decimal("1.0"),
                )
            )
            lp = LeavePolicy(
                id=uuid.uuid4(),
                company_id=fx["company_id"],
                name=lt,
                leave_type=lt,
                days_allowed=10.0,
                status="ACTIVE",
            )
            db.add(lp)
            await db.flush()
            db.add(
                LeavePolicyAssignmentRule(
                    id=uuid.uuid4(),
                    company_id=fx["company_id"],
                    leave_policy_id=lp.id,
                    priority=1,
                    is_active=True,
                )
            )
        base_d = date(2027, 6, 1)
        for i in range(50):
            d = base_d + timedelta(days=i)
            db.add(
                LeaveRequest(
                    id=uuid.uuid4(),
                    employee_id=fx["emp_id"],
                    leave_type="Casual Leave",
                    start_date=d,
                    end_date=d,
                    total_days=Decimal("1.0"),
                    reason=f"Perf test item {i}",
                    status="PENDING" if i % 2 == 0 else "APPROVED",
                    duration_type="FULL_DAY",
                )
            )
        await db.commit()

    # Pre-warm connection pool (simulates live server worker pool after TestClient dispose)
    async def _warm_pool_conn() -> None:
        async with AsyncSessionLocal() as s:
            await s.execute(text("SELECT 1"))

    await asyncio.gather(*[_warm_pool_conn() for _ in range(10)])

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Warm auth cache & prepared statements once
        await client.get("/api/v1/leaves/pending", headers={"Authorization": f"Bearer {fx['hr1_token']}"})
        await client.get("/api/v1/leaves/history", headers={"Authorization": f"Bearer {fx['emp_token']}"})
        await client.get("/api/v1/leaves/balances", headers={"Authorization": f"Bearer {fx['emp_token']}"})

        for url, tok in (
            ("/api/v1/leaves/pending?page=1&limit=100", fx["hr1_token"]),
            ("/api/v1/leaves/history?page=1&limit=100", fx["emp_token"]),
            ("/api/v1/leaves/balances", fx["emp_token"]),
        ):
            async def hit(u=url, t=tok):
                t0 = time.perf_counter()
                r = await client.get(u, headers={"Authorization": f"Bearer {t}"})
                return (time.perf_counter() - t0) * 1000.0, r.status_code

            results = await asyncio.gather(*[hit() for _ in range(10)])
            assert all(code == 200 for _, code in results)
            latencies = sorted(ms for ms, _ in results)
            p95 = latencies[int(0.95 * len(latencies)) - 1]
            assert p95 < 500.0, f"{url} concurrent p95={p95:.1f}ms exceeded 500ms"
