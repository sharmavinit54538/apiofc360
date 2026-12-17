"""Comprehensive PostgreSQL integration tests for HR Admin -> Executive leave approval workflow.

Runs strictly against an isolated test database (never equnixsphere_prod).
"""

from __future__ import annotations

import asyncio
import io
import os
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest
from dotenv import dotenv_values
from sqlalchemy import select
from sqlalchemy.engine import make_url

# Select isolated test DB BEFORE importing app.db.database
_env_vals = dotenv_values(".env")
if "DATABASE_URL" not in os.environ and _env_vals.get("DATABASE_URL"):
    _u = make_url(_env_vals["DATABASE_URL"])
    if _u.database == "equnixsphere_prod":
        _u = _u.set(database="ofc360_remediation_test")
    os.environ["DATABASE_URL"] = str(_u.render_as_string(hide_password=False))

assert "equnixsphere_prod" not in os.environ.get("DATABASE_URL", ""), (
    "Refusing to run tests against production database!"
)

from app.attendance.models.attendance import Attendance, AttendanceState  # noqa: E402
from app.db.database import AsyncSessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import invalidate_auth_active_cache  # noqa: E402
from app.models.company import Company  # noqa: E402
from app.models.department import Department  # noqa: E402
from app.models.employee import Employee  # noqa: E402
from app.models.employee_leave_policy import EmployeeLeavePolicy  # noqa: E402
from app.models.leave import (  # noqa: E402
    LeaveApproverReassignment,
    LeaveBalanceTransaction,
    LeaveRequest,
    LeaveReviewEvent,
)
from app.models.manager import Manager  # noqa: E402
from app.models.notification import UserNotification  # noqa: E402
from app.models.payroll_models import PayrollPeriod  # noqa: E402
from app.models.settings_models import LeaveSettings  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.leave_authorization import MISSING_REPORTING_EXECUTIVE_MESSAGE  # noqa: E402
from app.services.whatsapp_bot_service import WhatsAppBotService  # noqa: E402
from app.utils.jwt import create_access_token  # noqa: E402


def _phone(seed: int) -> str:
    return f"9{(uuid.uuid4().int + seed) % 10**9:09d}"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _create_org_fixture(
    *,
    assign_exec_to_hr1: bool = True,
    with_executives: bool = True,
) -> dict:
    """Create an isolated tenant with HR Admins, Executives, Manager, Employee, and Super Admin."""
    async with AsyncSessionLocal() as db:
        cid = uuid.uuid4()
        comp = Company(id=cid, name=f"HrExec-{cid.hex[:8]}")
        db.add(comp)
        await db.flush()

        dept_hr = Department(
            id=uuid.uuid4(),
            company_id=cid,
            department_code=f"HR{cid.hex[:4].upper()}",
            department_name="Human Resources",
            normalized_code=f"hr{cid.hex[:4]}",
            normalized_name="human resources",
            location="HQ",
            status="ACTIVE",
        )
        dept_exec = Department(
            id=uuid.uuid4(),
            company_id=cid,
            department_code=f"EX{cid.hex[:4].upper()}",
            department_name="Leadership",
            normalized_code=f"ex{cid.hex[:4]}",
            normalized_name="leadership",
            location="HQ",
            status="ACTIVE",
        )
        db.add_all([dept_hr, dept_exec])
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

        def _make_user(name: str, role: str, seed: int, *, active: bool = True, company_id=cid) -> User:
            return User(
                id=uuid.uuid4(),
                company_id=company_id,
                name=name,
                email=f"{role}_{seed}_{cid.hex[:6]}@test.local",
                phone=_phone(seed),
                password_hash="x",
                role=role,
                is_active=active,
                is_verified=True,
                account_status="ACTIVE" if active else "DEACTIVATED",
            )

        hr1_u = _make_user("Priya HR", "hr_admin", 1)
        hr2_u = _make_user("Rohan HR", "hr_admin", 2)
        mgr_u = _make_user("Meera Manager", "manager", 3)
        emp_u = _make_user("Alice Employee", "employee", 4)

        super_u = (
            await db.execute(select(User).where(User.role == "super_admin").limit(1))
        ).scalars().first()
        users = [hr1_u, hr2_u, mgr_u, emp_u]
        if not super_u:
            super_u = User(
                id=uuid.uuid4(),
                company_id=None,
                name="Platform Super",
                email="superadmin@ofc360.com",
                phone="9000000001",
                password_hash="x",
                role="super_admin",
                is_active=True,
                is_verified=True,
                account_status="ACTIVE",
            )
            users.append(super_u)
        exec1_u = exec2_u = exec_inactive_u = None
        if with_executives:
            exec1_u = _make_user("Vikram CEO", "executive", 6)
            exec2_u = _make_user("Ananya COO", "executive", 7)
            exec_inactive_u = _make_user("Inactive CXO", "executive", 8, active=False)
            users.extend([exec1_u, exec2_u, exec_inactive_u])

        db.add_all(users)
        await db.flush()

        def _make_emp(
            u: User,
            code_prefix: str,
            first: str,
            last: str,
            dept: Department,
            designation: str,
            *,
            role_col: str | None = None,
            active: bool = True,
            reporting_manager_id=None,
        ) -> Employee:
            return Employee(
                id=uuid.uuid4(),
                user_id=u.id,
                company_id=cid,
                employee_id=f"{code_prefix}{cid.hex[:4].upper()}",
                first_name=first,
                last_name=last,
                personal_email=u.email,
                company_email=u.email,
                phone=u.phone,
                department=dept.department_name,
                department_id=dept.id,
                designation=designation,
                role=role_col or u.role,
                reporting_manager_id=reporting_manager_id,
                manager_id=reporting_manager_id,
                joining_date=date(2023, 1, 1),
                status="ACTIVE" if active else "INACTIVE",
                employment_status="ACTIVE" if active else "INACTIVE",
                is_active=active,
                is_deleted=False,
            )

        exec1_emp = exec2_emp = exec_inactive_emp = None
        if with_executives:
            exec1_emp = _make_emp(exec1_u, "EXE1", "Vikram", "CEO", dept_exec, "Chief Executive Officer")
            exec2_emp = _make_emp(exec2_u, "EXE2", "Ananya", "COO", dept_exec, "Chief Operating Officer")
            exec_inactive_emp = _make_emp(
                exec_inactive_u, "EXIN", "Inactive", "CXO", dept_exec, "Former Director", active=False
            )
            db.add_all([exec1_emp, exec2_emp, exec_inactive_emp])
            await db.flush()

        mgr_emp = _make_emp(mgr_u, "MGR", "Meera", "Manager", dept_hr, "Operations Manager")
        db.add(mgr_emp)
        await db.flush()

        db.add(
            Manager(
                id=uuid.uuid4(),
                user_id=mgr_u.id,
                company_id=cid,
                manager_id=f"MGRP{cid.hex[:4].upper()}",
                first_name="Meera",
                last_name="Manager",
                personal_email=mgr_u.email,
                phone=mgr_u.phone,
                department=dept_hr.department_name,
                department_id=dept_hr.id,
                designation="Operations Manager",
                joining_date=date(2023, 1, 1),
                status="ACTIVE",
                is_active=True,
                can_approve_leave=True,
            )
        )

        hr1_mgr_id = exec1_emp.id if (with_executives and assign_exec_to_hr1) else None
        hr1_emp = _make_emp(
            hr1_u,
            "HRA1",
            "Priya",
            "HR",
            dept_hr,
            "HR Admin Lead",
            reporting_manager_id=hr1_mgr_id,
        )
        hr2_emp = _make_emp(
            hr2_u,
            "HRA2",
            "Rohan",
            "HR",
            dept_hr,
            "HR Operations Admin",
            reporting_manager_id=exec2_emp.id if with_executives else None,
        )
        emp = _make_emp(
            emp_u,
            "EMP1",
            "Alice",
            "Employee",
            dept_hr,
            "HR Associate",
            reporting_manager_id=mgr_emp.id,
        )
        db.add_all([hr1_emp, hr2_emp, emp])
        await db.flush()

        for target_emp in (hr1_emp, hr2_emp, emp, mgr_emp):
            db.add(
                EmployeeLeavePolicy(
                    id=uuid.uuid4(),
                    employee_id=target_emp.id,
                    leave_type="Casual Leave",
                    total_days=Decimal("10.0"),
                    used_days=Decimal("0.0"),
                )
            )
            db.add(
                EmployeeLeavePolicy(
                    id=uuid.uuid4(),
                    employee_id=target_emp.id,
                    leave_type="Sick Leave",
                    total_days=Decimal("5.0"),
                    used_days=Decimal("0.0"),
                )
            )
        await db.commit()

        for u in users:
            await invalidate_auth_active_cache(u.id, u.company_id)

        fx = {
            "company_id": cid,
            "hr1_u": hr1_u.id,
            "hr1_emp": hr1_emp.id,
            "hr1_token": create_access_token(hr1_u.id, "hr_admin", cid),
            "hr2_u": hr2_u.id,
            "hr2_emp": hr2_emp.id,
            "hr2_token": create_access_token(hr2_u.id, "hr_admin", cid),
            "mgr_u": mgr_u.id,
            "mgr_emp": mgr_emp.id,
            "mgr_token": create_access_token(mgr_u.id, "manager", cid),
            "emp_u": emp_u.id,
            "emp_id": emp.id,
            "emp_token": create_access_token(emp_u.id, "employee", cid),
            "super_u": super_u.id,
            "super_token": create_access_token(super_u.id, "super_admin", None),
        }
        if with_executives:
            fx.update(
                {
                    "exec1_u": exec1_u.id,
                    "exec1_emp": exec1_emp.id,
                    "exec1_token": create_access_token(exec1_u.id, "executive", cid),
                    "exec2_u": exec2_u.id,
                    "exec2_emp": exec2_emp.id,
                    "exec2_token": create_access_token(exec2_u.id, "executive", cid),
                    "exec_inactive_u": exec_inactive_u.id,
                    "exec_inactive_emp": exec_inactive_emp.id,
                }
            )
        return fx


async def _apply(
    client: httpx.AsyncClient,
    token: str,
    start_d: date,
    end_d: date,
    *,
    leave_type: str = "Casual Leave",
    duration_type: str = "FULL_DAY",
    idempotency_key: str | None = None,
) -> httpx.Response:
    headers = _auth(token)
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return await client.post(
        "/api/v1/leaves/apply",
        json={
            "leave_type": leave_type,
            "start_date": start_d.isoformat(),
            "end_date": end_d.isoformat(),
            "reason": "Personal family travel request",
            "duration_type": duration_type,
        },
        headers=headers,
    )


@pytest.mark.asyncio
async def test_assign_hr_admin_to_executive_and_validation_guards():
    fx_a = await _create_org_fixture(assign_exec_to_hr1=False, with_executives=True)
    fx_b = await _create_org_fixture(assign_exec_to_hr1=False, with_executives=True)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Active Executives dropdown endpoint lists ONLY active same-company Executives
        exec_list_resp = await client.get(
            "/api/v1/employees/executives", headers=_auth(fx_a["hr1_token"])
        )
        assert exec_list_resp.status_code == 200, exec_list_resp.text
        exec_ids = {item["id"] for item in exec_list_resp.json()["data"]}
        assert str(fx_a["exec1_emp"]) in exec_ids
        assert str(fx_a["exec2_emp"]) in exec_ids
        assert str(fx_a["exec_inactive_emp"]) not in exec_ids
        assert str(fx_b["exec1_emp"]) not in exec_ids
        assert str(fx_a["mgr_emp"]) not in exec_ids

        # Check metadata fields returned for dropdown display
        exec1_item = next(
            i for i in exec_list_resp.json()["data"] if i["id"] == str(fx_a["exec1_emp"])
        )
        assert exec1_item["full_name"] == "Vikram CEO"
        assert exec1_item["designation"] == "Chief Executive Officer"
        assert exec1_item["department"] == "Leadership"

        # Non-HR role cannot query /employees/executives
        forbidden_list = await client.get(
            "/api/v1/employees/executives", headers=_auth(fx_a["exec1_token"])
        )
        assert forbidden_list.status_code == 403

        # Self-reporting rejected
        self_rep = await client.patch(
            f"/api/v1/employees/{fx_a['hr1_emp']}",
            json={"reporting_manager_id": str(fx_a["hr1_emp"])},
            headers=_auth(fx_a["hr1_token"]),
        )
        assert self_rep.status_code in (400, 422), self_rep.text

        # Non-Executive manager rejected for HR Admin
        non_exec = await client.patch(
            f"/api/v1/employees/{fx_a['hr1_emp']}",
            json={"reporting_manager_id": str(fx_a["mgr_emp"])},
            headers=_auth(fx_a["hr1_token"]),
        )
        assert non_exec.status_code in (400, 422), non_exec.text

        # Inactive Executive rejected
        inactive_exec = await client.patch(
            f"/api/v1/employees/{fx_a['hr1_emp']}",
            json={"reporting_manager_id": str(fx_a["exec_inactive_emp"])},
            headers=_auth(fx_a["hr1_token"]),
        )
        assert inactive_exec.status_code in (400, 422), inactive_exec.text

        # Cross-company Executive rejected
        cross_co = await client.patch(
            f"/api/v1/employees/{fx_a['hr1_emp']}",
            json={"reporting_manager_id": str(fx_b["exec1_emp"])},
            headers=_auth(fx_a["hr1_token"]),
        )
        assert cross_co.status_code in (400, 404, 422), cross_co.text

        # Valid assignment HR1 -> Exec1 (while attempting role downgrade to employee)
        ok_assign = await client.patch(
            f"/api/v1/employees/{fx_a['hr1_emp']}",
            json={"reporting_manager_id": str(fx_a["exec1_emp"]), "role": "employee"},
            headers=_auth(fx_a["hr1_token"]),
        )
        assert ok_assign.status_code in (400, 403, 200), ok_assign.text
        if ok_assign.status_code in (400, 403):
            # Good: explicit downgrade blocked; now assign cleanly without changing role
            ok_assign = await client.patch(
                f"/api/v1/employees/{fx_a['hr1_emp']}",
                json={"reporting_manager_id": str(fx_a["exec1_emp"])},
                headers=_auth(fx_a["hr1_token"]),
            )
            assert ok_assign.status_code == 200, ok_assign.text

        async with AsyncSessionLocal() as db:
            hr1_db = await db.get(Employee, fx_a["hr1_emp"])
            hr1_user = await db.get(User, fx_a["hr1_u"])
            assert hr1_db.reporting_manager_id == fx_a["exec1_emp"]
            assert hr1_db.manager_id == fx_a["exec1_emp"]
            # Role strictly preserved as hr_admin!
            assert (hr1_user.role.value if hasattr(hr1_user.role, "value") else hr1_user.role).lower() == "hr_admin"

            # Circular reporting guard: Exec1 cannot report to HR1
            circ = await client.patch(
                f"/api/v1/employees/{fx_a['exec1_emp']}",
                json={"reporting_manager_id": str(fx_a["hr1_emp"])},
                headers=_auth(fx_a["hr1_token"]),
            )
            assert circ.status_code in (400, 409, 422), circ.text


@pytest.mark.asyncio
async def test_hr_admin_apply_routing_notifications_and_all_channels():
    fx = await _create_org_fixture(assign_exec_to_hr1=True, with_executives=True)
    transport = httpx.ASGITransport(app=app)
    start_d = date(2027, 5, 3)  # Monday
    end_d = date(2027, 5, 4)    # Tuesday (2 days)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ctx = await client.get("/api/v1/leaves/approver-context", headers=_auth(fx["hr1_token"]))
        assert ctx.status_code == 200, ctx.text
        ctx_data = ctx.json()["data"]
        assert ctx_data["can_apply_leave"] is True
        assert ctx_data["requires_reporting_executive"] is True
        assert ctx_data["reporting_executive"]["id"] == str(fx["exec1_emp"])

        idem = f"idem-{uuid.uuid4().hex}"
        r1 = await _apply(client, fx["hr1_token"], start_d, end_d, idempotency_key=idem)
        assert r1.status_code == 201, r1.text
        leave_id = r1.json()["data"]["id"]
        assert r1.json()["data"]["status"] == "PENDING"

        # Idempotent retry must NOT duplicate notification
        r2 = await _apply(client, fx["hr1_token"], start_d, end_d, idempotency_key=idem)
        assert r2.status_code in (200, 201), r2.text
        assert r2.json()["data"]["id"] == leave_id

        # DB check: applicant_role, assigned_approver_id, exact notification, zero leak
        async with AsyncSessionLocal() as db:
            lr = await db.get(LeaveRequest, uuid.UUID(leave_id))
            assert lr.applicant_role == "hr_admin"
            assert lr.assigned_approver_id == fx["exec1_emp"]

            notifs = list(
                (
                    await db.execute(
                        select(UserNotification).where(
                            UserNotification.company_id == fx["company_id"]
                        )
                    )
                )
                .scalars()
                .all()
            )
            exec1_notifs = [n for n in notifs if n.recipient_id == fx["exec1_u"]]
            assert len(exec1_notifs) == 1, f"Expected 1 exec1 notification, got {exec1_notifs}"
            assert exec1_notifs[0].body == "New leave request from Priya HR for 2 day(s)."
            assert f"requestId={leave_id}" in (exec1_notifs[0].link or "")
            assert "/dashboard/executive/leave-approvals" in (exec1_notifs[0].link or "")

            # Nobody else received a notification!
            other_recipients = {n.recipient_id for n in notifs if n.recipient_id != fx["exec1_u"]}
            assert not other_recipients, f"Unexpected notification recipients: {other_recipients}"

        # Assigned Exec1 sees it across ALL channels
        p_exec1 = await client.get("/api/v1/leaves/pending", headers=_auth(fx["exec1_token"]))
        assert p_exec1.status_code == 200, p_exec1.text
        assert [x["id"] for x in p_exec1.json()["data"]] == [leave_id]

        ex_list = await client.get(
            "/api/v1/executive/leave-approvals?tab=pending", headers=_auth(fx["exec1_token"])
        )
        assert ex_list.status_code == 200, ex_list.text
        assert ex_list.json()["meta"]["total"] == 1
        assert ex_list.json()["data"][0]["id"] == leave_id
        assert ex_list.json()["data"][0]["assigned_executive_id"] == str(fx["exec1_emp"])

        ex_sum = await client.get(
            "/api/v1/executive/leave-approvals/summary", headers=_auth(fx["exec1_token"])
        )
        assert ex_sum.status_code == 200, ex_sum.text
        assert ex_sum.json()["data"]["pending_approvals"] == 1
        assert ex_sum.json()["data"]["total_requests"] == 1

        pwa_exec1 = await client.get("/api/v2/pwa/approvals", headers=_auth(fx["exec1_token"]))
        assert pwa_exec1.status_code == 200, pwa_exec1.text
        assert leave_id in str(pwa_exec1.json())

        # WhatsApp bot _approvals shows the request to Exec1 and NOT to HR2 or Exec2
        async with AsyncSessionLocal() as db:
            wa = WhatsAppBotService(db)
            e1_u = await db.get(User, fx["exec1_u"])
            e1_emp = await db.get(Employee, fx["exec1_emp"])
            wa_e1 = await wa._approvals(e1_u, e1_emp)
            assert "Priya HR" in wa_e1

            h2_u = await db.get(User, fx["hr2_u"])
            h2_emp = await db.get(Employee, fx["hr2_emp"])
            wa_h2 = await wa._approvals(h2_u, h2_emp)
            assert "Priya HR" not in wa_h2

            e2_u = await db.get(User, fx["exec2_u"])
            e2_emp = await db.get(Employee, fx["exec2_emp"])
            wa_e2 = await wa._approvals(e2_u, e2_emp)
            assert "Priya HR" not in wa_e2

        # Other HR Admin, Manager, and Unassigned Exec2 MUST NOT see it in pending lists
        for role_tok in (fx["hr2_token"], fx["mgr_token"], fx["exec2_token"], fx["hr1_token"]):
            p_other = await client.get("/api/v1/leaves/pending", headers=_auth(role_tok))
            assert p_other.status_code == 200, p_other.text
            assert leave_id not in [x["id"] for x in p_other.json()["data"]]

        mgr_reqs = await client.get("/api/v1/manager/leaves/requests", headers=_auth(fx["mgr_token"]))
        assert mgr_reqs.status_code == 200, mgr_reqs.text
        assert leave_id not in [x["id"] for x in mgr_reqs.json()["data"]]


@pytest.mark.asyncio
async def test_assigned_executive_approve_balance_attendance_audit_and_reject():
    fx = await _create_org_fixture(assign_exec_to_hr1=True, with_executives=True)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1) Approve flow
        d1 = date(2027, 5, 10)  # Monday
        r_app = await _apply(client, fx["hr1_token"], d1, d1)
        assert r_app.status_code == 201, r_app.text
        approve_id = r_app.json()["data"]["id"]

        rev_ok = await client.post(
            f"/api/v1/executive/leave-approvals/{approve_id}/review",
            json={"status": "APPROVED"},
            headers=_auth(fx["exec1_token"]),
        )
        assert rev_ok.status_code == 200, rev_ok.text
        assert rev_ok.json()["data"]["status"] == "APPROVED"

        # 2) Reject flow: mandatory reason enforced
        d2 = date(2027, 5, 12)  # Wednesday
        r_rej = await _apply(client, fx["hr1_token"], d2, d2)
        assert r_rej.status_code == 201, r_rej.text
        reject_id = r_rej.json()["data"]["id"]

        bad_rej = await client.post(
            f"/api/v1/executive/leave-approvals/{reject_id}/review",
            json={"status": "REJECTED", "rejection_reason": ""},
            headers=_auth(fx["exec1_token"]),
        )
        assert bad_rej.status_code in (400, 422), bad_rej.text

        ok_rej = await client.post(
            f"/api/v1/executive/leave-approvals/{reject_id}/review",
            json={"status": "REJECTED", "rejection_reason": "Board meeting conflict"},
            headers=_auth(fx["exec1_token"]),
        )
        assert ok_rej.status_code == 200, ok_rej.text
        assert ok_rej.json()["data"]["status"] == "REJECTED"

        # Verify summary counts
        ex_sum = await client.get(
            "/api/v1/executive/leave-approvals/summary", headers=_auth(fx["exec1_token"])
        )
        assert ex_sum.status_code == 200
        sdata = ex_sum.json()["data"]
        assert sdata["pending_approvals"] == 0
        assert sdata["approved_this_month"] == 1
        assert sdata["rejected_this_month"] == 1
        assert sdata["total_requests"] == 2

        # Verify DB balance, attendance, notifications, and audit events
        async with AsyncSessionLocal() as db:
            pol = (
                await db.execute(
                    select(EmployeeLeavePolicy).where(
                        EmployeeLeavePolicy.employee_id == fx["hr1_emp"],
                        EmployeeLeavePolicy.leave_type == "Casual Leave",
                    )
                )
            ).scalar_one()
            assert pol.used_days == Decimal("1.0")

            txns = list(
                (
                    await db.execute(
                        select(LeaveBalanceTransaction).where(
                            LeaveBalanceTransaction.leave_request_id == uuid.UUID(approve_id)
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(txns) == 1

            att = (
                await db.execute(
                    select(Attendance).where(
                        Attendance.employee_id == fx["hr1_emp"],
                        Attendance.date == d1,
                    )
                )
            ).scalar_one_or_none()
            assert att is not None
            assert att.leave_request_id == uuid.UUID(approve_id)
            assert att.status == "Casual Leave"

            hr_notifs = list(
                (
                    await db.execute(
                        select(UserNotification).where(UserNotification.recipient_id == fx["hr1_u"])
                    )
                )
                .scalars()
                .all()
            )
            messages = {n.body for n in hr_notifs}
            assert "Your leave request has been approved by Vikram CEO." in messages
            assert (
                "Your leave request has been rejected by Vikram CEO. Reason: Board meeting conflict."
                in messages
            )
            for n in hr_notifs:
                assert "/dashboard/leaves?requestId=" in (n.link or "")

            ev_app = (
                await db.execute(
                    select(LeaveReviewEvent).where(
                        LeaveReviewEvent.leave_request_id == uuid.UUID(approve_id)
                    )
                )
            ).scalar_one()
            assert ev_app.applicant_id == fx["hr1_emp"]
            assert ev_app.applicant_role == "hr_admin"
            assert ev_app.assigned_executive_id == fx["exec1_emp"]
            assert ev_app.reviewer_role == "executive"
            assert ev_app.previous_status == "PENDING"
            assert ev_app.new_status == "APPROVED"

            ev_rej = (
                await db.execute(
                    select(LeaveReviewEvent).where(
                        LeaveReviewEvent.leave_request_id == uuid.UUID(reject_id)
                    )
                )
            ).scalar_one()
            assert ev_rej.new_status == "REJECTED"
            assert ev_rej.reason == "Board meeting conflict"


@pytest.mark.asyncio
async def test_unauthorized_approvals_and_cross_company_denied():
    fx_a = await _create_org_fixture(assign_exec_to_hr1=True, with_executives=True)
    fx_b = await _create_org_fixture(assign_exec_to_hr1=True, with_executives=True)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        d = date(2027, 5, 17)
        r = await _apply(client, fx_a["hr1_token"], d, d)
        assert r.status_code == 201, r.text
        hr_leave_id = r.json()["data"]["id"]

        # Employee applies for leave too (unrelated to Exec1)
        r_emp = await _apply(client, fx_a["emp_token"], date(2027, 5, 18), date(2027, 5, 18))
        assert r_emp.status_code == 201, r_emp.text
        emp_leave_id = r_emp.json()["data"]["id"]

        # Denied reviewers for HR Admin's leave
        denied_tokens = [
            ("self", fx_a["hr1_token"]),
            ("other_hr", fx_a["hr2_token"]),
            ("unassigned_exec", fx_a["exec2_token"]),
            ("manager", fx_a["mgr_token"]),
            ("super_admin", fx_a["super_token"]),
            ("cross_company_exec", fx_b["exec1_token"]),
            ("cross_company_hr", fx_b["hr1_token"]),
        ]
        for label, tok in denied_tokens:
            resp = await client.post(
                f"/api/v1/leaves/{hr_leave_id}/review",
                json={"status": "APPROVED"},
                headers=_auth(tok),
            )
            assert resp.status_code in (403, 404), f"{label} unexpectedly got {resp.status_code}: {resp.text}"

        # Manager alternate endpoint also denies HR Admin leave
        mgr_alt = await client.post(
            f"/api/v1/manager/leaves/{hr_leave_id}/review",
            json={"status": "APPROVED"},
            headers=_auth(fx_a["mgr_token"]),
        )
        assert mgr_alt.status_code == 403, mgr_alt.text

        # Unassigned Executive cannot review regular employee's leave or view its details
        exec_emp_rev = await client.post(
            f"/api/v1/leaves/{emp_leave_id}/review",
            json={"status": "APPROVED"},
            headers=_auth(fx_a["exec1_token"]),
        )
        assert exec_emp_rev.status_code == 403, exec_emp_rev.text

        exec_emp_view = await client.get(
            f"/api/v1/leaves/{emp_leave_id}", headers=_auth(fx_a["exec1_token"])
        )
        assert exec_emp_view.status_code in (403, 404), exec_emp_view.text

        exec2_hr_view = await client.get(
            f"/api/v1/executive/leave-approvals/{hr_leave_id}", headers=_auth(fx_a["exec2_token"])
        )
        assert exec2_hr_view.status_code in (403, 404), exec2_hr_view.text


@pytest.mark.asyncio
async def test_missing_executive_and_legacy_pending_recovery():
    fx = await _create_org_fixture(assign_exec_to_hr1=False, with_executives=False)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Company with zero Executives
        ex_list = await client.get("/api/v1/employees/executives", headers=_auth(fx["hr1_token"]))
        assert ex_list.status_code == 200
        assert ex_list.json()["data"] == []

        ctx = await client.get("/api/v1/leaves/approver-context", headers=_auth(fx["hr1_token"]))
        assert ctx.status_code == 200
        assert ctx.json()["data"]["can_apply_leave"] is False
        assert ctx.json()["data"]["blocking_reason"] == MISSING_REPORTING_EXECUTIVE_MESSAGE

        blocked = await _apply(client, fx["hr1_token"], date(2027, 6, 1), date(2027, 6, 1))
        assert blocked.status_code in (400, 422), blocked.text
        assert MISSING_REPORTING_EXECUTIVE_MESSAGE in blocked.text

        # Seed a legacy pending HR Admin leave (applicant_role=NULL, assigned_approver_id=NULL)
        legacy_id = uuid.uuid4()
        new_exec_u_id = uuid.uuid4()
        new_exec_emp_id = uuid.uuid4()
        async with AsyncSessionLocal() as db:
            db.add(
                LeaveRequest(
                    id=legacy_id,
                    employee_id=fx["hr1_emp"],
                    leave_type="Casual Leave",
                    start_date=date(2027, 6, 2),
                    end_date=date(2027, 6, 2),
                    total_days=Decimal("1.0"),
                    duration_type="FULL_DAY",
                    reason="Legacy pending leave",
                    status="PENDING",
                    applicant_role=None,
                    assigned_approver_id=None,
                )
            )
            exec_u = User(
                id=new_exec_u_id,
                company_id=fx["company_id"],
                name="New Exec",
                email=f"newexec_{uuid.uuid4().hex[:6]}@test.local",
                phone=_phone(99),
                password_hash="x",
                role="executive",
                is_active=True,
                is_verified=True,
                account_status="ACTIVE",
            )
            db.add(exec_u)
            await db.flush()
            db.add(
                Employee(
                    id=new_exec_emp_id,
                    user_id=new_exec_u_id,
                    company_id=fx["company_id"],
                    employee_id=f"NEXE{uuid.uuid4().hex[:4].upper()}",
                    first_name="New",
                    last_name="Exec",
                    personal_email=exec_u.email,
                    phone=exec_u.phone,
                    department="Leadership",
                    designation="Managing Director",
                    role="executive",
                    joining_date=date(2023, 1, 1),
                    status="ACTIVE",
                    employment_status="ACTIVE",
                    is_active=True,
                    is_deleted=False,
                )
            )
            await db.commit()
        await invalidate_auth_active_cache(new_exec_u_id, fx["company_id"])
        new_exec_token = create_access_token(new_exec_u_id, "executive", fx["company_id"])

        # Assign the new Executive -> legacy pending leave becomes reviewable by them
        assign = await client.patch(
            f"/api/v1/employees/{fx['hr1_emp']}",
            json={"reporting_manager_id": str(new_exec_emp_id)},
            headers=_auth(fx["hr1_token"]),
        )
        assert assign.status_code == 200, assign.text

        rev = await client.post(
            f"/api/v1/leaves/{legacy_id}/review",
            json={"status": "APPROVED"},
            headers=_auth(new_exec_token),
        )
        assert rev.status_code == 200, rev.text
        assert rev.json()["data"]["status"] == "APPROVED"


@pytest.mark.asyncio
async def test_reassignment_and_executive_deactivation_preserve_history():
    fx = await _create_org_fixture(assign_exec_to_hr1=True, with_executives=True)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1) Historical approved leave reviewed by Exec1
        d_hist = date(2027, 6, 7)
        rh = await _apply(client, fx["hr1_token"], d_hist, d_hist)
        assert rh.status_code == 201
        hist_id = rh.json()["data"]["id"]
        app_h = await client.post(
            f"/api/v1/executive/leave-approvals/{hist_id}/review",
            json={"status": "APPROVED"},
            headers=_auth(fx["exec1_token"]),
        )
        assert app_h.status_code == 200

        # 2) Pending leave initially routed to Exec1
        d_pend = date(2027, 6, 9)
        rp = await _apply(client, fx["hr1_token"], d_pend, d_pend)
        assert rp.status_code == 201
        pend_id = rp.json()["data"]["id"]

        # Reassign HR1 -> Exec2
        reassign = await client.patch(
            f"/api/v1/employees/{fx['hr1_emp']}",
            json={"reporting_manager_id": str(fx["exec2_emp"])},
            headers=_auth(fx["hr1_token"]),
        )
        assert reassign.status_code == 200, reassign.text

        # Exec1 authority revoked
        exec1_denied = await client.post(
            f"/api/v1/leaves/{pend_id}/review",
            json={"status": "APPROVED"},
            headers=_auth(fx["exec1_token"]),
        )
        assert exec1_denied.status_code == 403, exec1_denied.text

        exec1_pend = await client.get("/api/v1/leaves/pending", headers=_auth(fx["exec1_token"]))
        assert pend_id not in [x["id"] for x in exec1_pend.json()["data"]]

        # Exec2 received authority & notification; historical leave untouched
        exec2_pend = await client.get("/api/v1/leaves/pending", headers=_auth(fx["exec2_token"]))
        assert pend_id in [x["id"] for x in exec2_pend.json()["data"]]

        async with AsyncSessionLocal() as db:
            hist_lr = await db.get(LeaveRequest, uuid.UUID(hist_id))
            pend_lr = await db.get(LeaveRequest, uuid.UUID(pend_id))
            assert hist_lr.assigned_approver_id == fx["exec1_emp"]
            assert hist_lr.reviewed_by_id == fx["exec1_u"]
            assert pend_lr.assigned_approver_id == fx["exec2_emp"]

            reassignments = list(
                (
                    await db.execute(
                        select(LeaveApproverReassignment).where(
                            LeaveApproverReassignment.leave_request_id == uuid.UUID(pend_id)
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(reassignments) == 1
            assert reassignments[0].previous_executive_id == fx["exec1_emp"]
            assert reassignments[0].new_executive_id == fx["exec2_emp"]

            exec2_notifs = list(
                (
                    await db.execute(
                        select(UserNotification).where(UserNotification.recipient_id == fx["exec2_u"])
                    )
                )
                .scalars()
                .all()
            )
            assert any(f"requestId={pend_id}" in (n.link or "") for n in exec2_notifs)

        # Deactivate Exec2 via dedicated endpoint -> pending leave stays PENDING, assigned_approver_id cleared, HR1 notified
        deact = await client.post(
            f"/api/v1/employees/{fx['exec2_emp']}/deactivate",
            json={"reason": "Executive departed company"},
            headers=_auth(fx["hr1_token"]),
        )
        assert deact.status_code == 200, deact.text

        async with AsyncSessionLocal() as db:
            pend_after = await db.get(LeaveRequest, uuid.UUID(pend_id))
            assert pend_after.status == "PENDING"
            assert pend_after.assigned_approver_id is None
            hr1_notifs = list(
                (
                    await db.execute(
                        select(UserNotification).where(UserNotification.recipient_id == fx["hr1_u"])
                    )
                )
                .scalars()
                .all()
            )
            assert any("no longer active" in (n.body or "").lower() or "deactivated" in (n.body or "").lower() or "reporting executive" in (n.body or "").lower() for n in hr1_notifs)


@pytest.mark.asyncio
async def test_concurrent_duplicate_half_day_overlap_cancel_and_locked_payroll():
    fx = await _create_org_fixture(assign_exec_to_hr1=True, with_executives=True)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1) Half-day leave + concurrent approval attempts
        d_half = date(2027, 7, 5)  # Monday
        r_half = await _apply(
            client, fx["hr1_token"], d_half, d_half, duration_type="FIRST_HALF"
        )
        assert r_half.status_code == 201, r_half.text
        half_id = r_half.json()["data"]["id"]
        assert Decimal(str(r_half.json()["data"]["total_days"])) == Decimal("0.5")

        res1, res2 = await asyncio.gather(
            client.post(
                f"/api/v1/executive/leave-approvals/{half_id}/review",
                json={"status": "APPROVED"},
                headers=_auth(fx["exec1_token"]),
            ),
            client.post(
                f"/api/v1/leaves/{half_id}/review",
                json={"status": "APPROVED"},
                headers=_auth(fx["exec1_token"]),
            ),
        )
        # Concurrent identical approval by same Executive is idempotent (200) and deducts balance EXACTLY ONCE
        statuses = sorted([res1.status_code, res2.status_code])
        assert statuses[0] == 200 and statuses[1] in (200, 409), statuses

        async with AsyncSessionLocal() as db:
            half_txns = list(
                (
                    await db.execute(
                        select(LeaveBalanceTransaction).where(
                            LeaveBalanceTransaction.leave_request_id == uuid.UUID(half_id)
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(half_txns) == 1

        # Conflicting duplicate transition fails (409)
        dup = await client.post(
            f"/api/v1/executive/leave-approvals/{half_id}/review",
            json={"status": "REJECTED", "rejection_reason": "Too late"},
            headers=_auth(fx["exec1_token"]),
        )
        assert dup.status_code in (400, 409), dup.text

        # Overlapping date fails
        overlap = await _apply(client, fx["hr1_token"], d_half, d_half)
        assert overlap.status_code in (400, 409), overlap.text

        # Insufficient balance fails (Casual Leave total 10, used 0.5, request 12 weekdays)
        insuff = await _apply(client, fx["hr1_token"], date(2027, 7, 12), date(2027, 7, 27))
        assert insuff.status_code in (400, 409, 422), insuff.text

        # Cancelled leave cannot be approved
        d_can = date(2027, 7, 6)
        r_can = await _apply(client, fx["hr1_token"], d_can, d_can)
        assert r_can.status_code == 201
        can_id = r_can.json()["data"]["id"]
        do_can = await client.post(
            f"/api/v1/leaves/{can_id}/cancel", headers=_auth(fx["hr1_token"])
        )
        assert do_can.status_code == 200, do_can.text
        rev_can = await client.post(
            f"/api/v1/executive/leave-approvals/{can_id}/review",
            json={"status": "APPROVED"},
            headers=_auth(fx["exec1_token"]),
        )
        assert rev_can.status_code in (400, 409), rev_can.text

        # Locked payroll period blocks Executive approval
        d_lock = date(2027, 8, 2)
        r_lock = await _apply(client, fx["hr1_token"], d_lock, d_lock)
        assert r_lock.status_code == 201, r_lock.text
        lock_leave_id = r_lock.json()["data"]["id"]

        async with AsyncSessionLocal() as db:
            db.add(
                PayrollPeriod(
                    id=uuid.uuid4(),
                    company_id=fx["company_id"],
                    name="Aug 2027 Locked",
                    start_date=date(2027, 8, 1),
                    end_date=date(2027, 8, 31),
                    pay_date=date(2027, 9, 1),
                    period_month=8,
                    period_year=2027,
                    status="LOCKED",
                    is_locked=True,
                )
            )
            await db.commit()

        locked_rev = await client.post(
            f"/api/v1/executive/leave-approvals/{lock_leave_id}/review",
            json={"status": "APPROVED"},
            headers=_auth(fx["exec1_token"]),
        )
        assert locked_rev.status_code in (400, 403, 409), locked_rev.text

        # Balance deducted EXACTLY ONCE (0.5 days from half-day leave)
        async with AsyncSessionLocal() as db:
            pol = (
                await db.execute(
                    select(EmployeeLeavePolicy).where(
                        EmployeeLeavePolicy.employee_id == fx["hr1_emp"],
                        EmployeeLeavePolicy.leave_type == "Casual Leave",
                    )
                )
            ).scalar_one()
            assert pol.used_days == Decimal("0.5")


@pytest.mark.asyncio
async def test_existing_employee_manager_workflow_and_attachment_access():
    fx = await _create_org_fixture(assign_exec_to_hr1=True, with_executives=True)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1) Regular employee -> Manager workflow unchanged
        de = date(2027, 9, 6)  # Monday
        re = await _apply(client, fx["emp_token"], de, de)
        assert re.status_code == 201, re.text
        emp_lid = re.json()["data"]["id"]

        mgr_rev = await client.post(
            f"/api/v1/leaves/{emp_lid}/review",
            json={"status": "APPROVED"},
            headers=_auth(fx["mgr_token"]),
        )
        assert mgr_rev.status_code == 200, mgr_rev.text
        assert mgr_rev.json()["data"]["status"] == "APPROVED"

        # 2) Attachment authorization on HR Admin leave
        dh = date(2027, 9, 7)
        rh = await _apply(client, fx["hr1_token"], dh, dh, leave_type="Sick Leave")
        assert rh.status_code == 201, rh.text
        hr_lid = rh.json()["data"]["id"]

        from app.services.leave_attachment_service import LeaveAttachmentService
        from fastapi import UploadFile
        from starlette.datastructures import Headers

        async with AsyncSessionLocal() as db:
            upload = UploadFile(
                filename="medical_note.pdf",
                file=io.BytesIO(b"%PDF-1.4\n%test\n"),
                headers=Headers({"content-type": "application/pdf"}),
            )
            att = await LeaveAttachmentService(db).upload_attachment(
                leave_request_id=uuid.UUID(hr_lid),
                file=upload,
                uploader_id=fx["hr1_emp"],
                uploader_role="hr_admin",
                description="Doctor note",
            )
            await db.commit()
            att_id = str(att.id)

        # Applicant and assigned Executive can download
        dl_owner = await client.get(
            f"/api/v1/leaves/{hr_lid}/attachments/{att_id}/download",
            headers=_auth(fx["hr1_token"]),
        )
        assert dl_owner.status_code == 200, dl_owner.text

        dl_exec1 = await client.get(
            f"/api/v1/leaves/{hr_lid}/attachments/{att_id}/download",
            headers=_auth(fx["exec1_token"]),
        )
        assert dl_exec1.status_code == 200, dl_exec1.text

        # Unassigned Executive and another HR Admin denied (403/404 anti-enumeration)
        dl_exec2 = await client.get(
            f"/api/v1/leaves/{hr_lid}/attachments/{att_id}/download",
            headers=_auth(fx["exec2_token"]),
        )
        assert dl_exec2.status_code in (403, 404), dl_exec2.text

        dl_hr2 = await client.get(
            f"/api/v1/leaves/{hr_lid}/attachments/{att_id}/download",
            headers=_auth(fx["hr2_token"]),
        )
        assert dl_hr2.status_code in (403, 404), dl_hr2.text
