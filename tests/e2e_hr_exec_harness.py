"""Seed & verify harness for real Playwright E2E testing of the HR Admin -> Executive leave workflow.

Strictly uses isolated PostgreSQL database (ofc360_remediation_test), NEVER equnixsphere_prod.
Usage:
    python tests/e2e_hr_exec_harness.py seed
    python tests/e2e_hr_exec_harness.py verify <state_json_path>
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

# Always bind isolated test DB
_env_vals = dotenv_values(".env")
_u = make_url(_env_vals["DATABASE_URL"]).set(database="ofc360_remediation_test")
_test_url = str(_u.render_as_string(hide_password=False))
assert "equnixsphere_prod" not in _test_url, "Refusing to run against production DB!"
os.environ["DATABASE_URL"] = _test_url

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.attendance.models.attendance import Attendance  # noqa: E402
from app.db.database import AsyncSessionLocal, engine  # noqa: E402
from app.middleware.auth import invalidate_auth_active_cache  # noqa: E402
from app.models.company import Company  # noqa: E402
from app.models.department import Department  # noqa: E402
from app.models.employee import Employee  # noqa: E402
from app.models.employee_leave_policy import EmployeeLeavePolicy  # noqa: E402
from app.models.leave import (  # noqa: E402
    LeaveApproverReassignment,
    LeaveBalanceTransaction,
    LeaveRequest,
)
from app.models.notification import UserNotification  # noqa: E402
from app.models.roster_domain import (  # noqa: E402
    EmployeeWeeklyOffSchedule,
    ShiftRotationAssignment,
    ShiftRotationPattern,
    ShiftSwapRequest,
)
from app.models.settings_models import LeaveSettings  # noqa: E402
from app.models.shift import EmployeeShiftAssignment, Shift, ShiftChangeRequest  # noqa: E402
from app.models.shift_plan import ShiftPlanEntry  # noqa: E402
from app.models.user import User  # noqa: E402
from app.utils.security import hash_password  # noqa: E402

PASSWORD = "E2eTestPass@123"


def _phone(seed: int) -> str:
    return f"9{(uuid.uuid4().int + seed) % 10**9:09d}"


def _next_monday(after_date: date, weeks_ahead: int = 0) -> date:
    days_ahead = (0 - after_date.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return after_date + timedelta(days=days_ahead + weeks_ahead * 7)


async def seed() -> None:
    today = date.today()
    d_approve = _next_monday(today, 2)
    d_reject = d_approve + timedelta(days=2)     # Wednesday
    d_reassign = d_approve + timedelta(days=7)   # Next Monday
    future_shift_d = today + timedelta(days=10)
    past_d = today - timedelta(days=5)

    pw_hash = hash_password(PASSWORD)
    tag = uuid.uuid4().hex[:6]

    async with AsyncSessionLocal() as db:
        cid = uuid.uuid4()
        db.add(
            Company(
                id=cid,
                name=f"E2E Hardening Co {tag}",
                onboarding_completed=True,
                onboarding_step=5,
                company_profile={
                    "cin": "U72900MH2024PTC000001",
                    "gst_number": "27AABCU9603R1ZM",
                    "hr_signature_url": "uploads/signatures/e2e_sig.png",
                },
            )
        )
        await db.flush()

        dept_hr = Department(
            id=uuid.uuid4(),
            company_id=cid,
            department_code=f"HR{tag[:4].upper()}",
            department_name="Human Resources",
            normalized_code=f"hr{tag[:4]}",
            normalized_name="human resources",
            location="HQ",
            status="ACTIVE",
        )
        dept_exec = Department(
            id=uuid.uuid4(),
            company_id=cid,
            department_code=f"EX{tag[:4].upper()}",
            department_name="Leadership",
            normalized_code=f"ex{tag[:4]}",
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

        def _make_user(name: str, email: str, role: str, seed_n: int) -> User:
            return User(
                id=uuid.uuid4(),
                company_id=cid,
                name=name,
                email=email,
                phone=_phone(seed_n),
                password_hash=pw_hash,
                role=role,
                is_active=True,
                is_verified=True,
                onboarding_completed=True,
                account_status="ACTIVE",
            )

        hr1_u = _make_user("Priya HR", f"e2e.hr1.{tag}@example.com", "hr_admin", 1)
        hr2_u = _make_user("Rohan HR", f"e2e.hr2.{tag}@example.com", "hr_admin", 2)
        exec1_u = _make_user("Vikram CEO", f"e2e.exec1.{tag}@example.com", "executive", 3)
        exec2_u = _make_user("Ananya COO", f"e2e.exec2.{tag}@example.com", "executive", 4)
        peer_u = _make_user("Kiran Peer", f"e2e.peer.{tag}@example.com", "employee", 5)
        db.add_all([hr1_u, hr2_u, exec1_u, exec2_u, peer_u])
        await db.flush()

        def _make_emp(
            u: User,
            prefix: str,
            first: str,
            last: str,
            dept: Department,
            designation: str,
            rm_id=None,
        ) -> Employee:
            return Employee(
                id=uuid.uuid4(),
                user_id=u.id,
                company_id=cid,
                employee_id=f"{prefix}{tag[:4].upper()}",
                first_name=first,
                last_name=last,
                personal_email=u.email,
                company_email=u.email,
                phone=u.phone,
                department=dept.department_name,
                department_id=dept.id,
                designation=designation,
                role=u.role,
                reporting_manager_id=rm_id,
                manager_id=rm_id,
                joining_date=date(2023, 1, 1),
                status="ACTIVE",
                employment_status="ACTIVE",
                is_active=True,
                is_deleted=False,
                employee_onboarding_completed=True,
            )

        exec1_emp = _make_emp(exec1_u, "EX1", "Vikram", "CEO", dept_exec, "Chief Executive Officer")
        exec2_emp = _make_emp(exec2_u, "EX2", "Ananya", "COO", dept_exec, "Chief Operating Officer")
        peer_emp = _make_emp(peer_u, "PER", "Kiran", "Peer", dept_hr, "HR Coordinator")
        db.add_all([exec1_emp, exec2_emp, peer_emp])
        await db.flush()

        hr1_emp = _make_emp(hr1_u, "HR1", "Priya", "HR", dept_hr, "HR Admin Lead", rm_id=None)
        hr2_emp = _make_emp(hr2_u, "HR2", "Rohan", "HR", dept_hr, "HR Ops Admin", rm_id=exec2_emp.id)
        db.add_all([hr1_emp, hr2_emp])
        await db.flush()

        for emp in (hr1_emp, hr2_emp, peer_emp):
            db.add(
                EmployeeLeavePolicy(
                    id=uuid.uuid4(),
                    employee_id=emp.id,
                    leave_type="Casual Leave",
                    total_days=Decimal("10.0"),
                    used_days=Decimal("0.0"),
                )
            )

        # Seed future shifts, weekly off, rotation, shift change, shift swap, and historical attendance
        shift_day = Shift(
            id=uuid.uuid4(),
            company_id=cid,
            code=f"D{tag[:4].upper()}",
            name="Day Shift",
            start_time=time(9, 0),
            end_time=time(18, 0),
            duration_minutes=540,
            work_hours=9.0,
            is_active=True,
        )
        shift_eve = Shift(
            id=uuid.uuid4(),
            company_id=cid,
            code=f"E{tag[:4].upper()}",
            name="Evening Shift",
            start_time=time(14, 0),
            end_time=time(23, 0),
            duration_minutes=540,
            work_hours=9.0,
            is_active=True,
        )
        db.add_all([shift_day, shift_eve])
        await db.flush()

        plan_id = uuid.uuid4()
        await db.execute(
            text(
                """
                INSERT INTO shift_plans (
                    id, company_id, department, department_id, plan_type,
                    period_start, period_end, status, source, current_revision,
                    version, allow_split_shifts
                ) VALUES (
                    :id, :company_id, :department, :department_id, 'WEEKLY',
                    :period_start, :period_end,
                    CAST('PUBLISHED' AS shift_plan_status),
                    CAST('MANUAL' AS shift_plan_source),
                    1, 1, false
                )
                """
            ),
            {
                "id": plan_id,
                "company_id": cid,
                "department": dept_hr.department_name,
                "department_id": dept_hr.id,
                "period_start": today,
                "period_end": today + timedelta(days=30),
            },
        )
        hr_entry_id = uuid.uuid4()
        peer_entry_id = uuid.uuid4()
        for entry_id, emp_id, s_type, s_id in (
            (hr_entry_id, hr1_emp.id, "DAY", shift_day.id),
            (peer_entry_id, peer_emp.id, "EVENING", shift_eve.id),
        ):
            await db.execute(
                text(
                    """
                    INSERT INTO shift_plan_entries (
                        id, plan_id, company_id, employee_id, shift_date,
                        split_index, shift_type, shift_id, is_published_active,
                        is_weekly_off, is_override, approval_status
                    ) VALUES (
                        :id, :plan_id, :company_id, :employee_id, :shift_date,
                        1, :shift_type, :shift_id, true,
                        false, false, CAST('APPROVED' AS entry_approval_status)
                    )
                    """
                ),
                {
                    "id": entry_id,
                    "plan_id": plan_id,
                    "company_id": cid,
                    "employee_id": emp_id,
                    "shift_date": future_shift_d,
                    "shift_type": s_type,
                    "shift_id": s_id,
                },
            )

        open_assign = EmployeeShiftAssignment(
            id=uuid.uuid4(),
            company_id=cid,
            employee_id=hr1_emp.id,
            shift_id=shift_day.id,
            effective_from=today - timedelta(days=10),
            effective_to=None,
            is_temporary=False,
        )
        weekly_off = EmployeeWeeklyOffSchedule(
            id=uuid.uuid4(),
            company_id=cid,
            employee_id=hr1_emp.id,
            effective_from=today - timedelta(days=10),
            effective_to=None,
            pattern_type="FIXED",
            weekly_off_days=[5, 6],
            is_active=True,
        )
        pattern = ShiftRotationPattern(
            id=uuid.uuid4(),
            company_id=cid,
            name="E2E Cycle",
            code=f"R{tag[:4].upper()}",
            rotation_type="WEEKLY",
            cycle_length_days=14,
            sequence_json=[{"days": 7, "shift_id": str(shift_day.id)}],
            is_active=True,
        )
        db.add_all([open_assign, weekly_off, pattern])
        await db.flush()

        rotation = ShiftRotationAssignment(
            id=uuid.uuid4(),
            company_id=cid,
            pattern_id=pattern.id,
            employee_id=hr1_emp.id,
            start_date=today - timedelta(days=7),
            end_date=None,
            is_active=True,
        )
        change_req = ShiftChangeRequest(
            id=uuid.uuid4(),
            company_id=cid,
            employee_id=hr1_emp.id,
            current_shift_id=shift_day.id,
            requested_shift_id=shift_eve.id,
            effective_date=future_shift_d,
            reason="E2E shift change",
            status="PENDING",
        )
        swap_req = ShiftSwapRequest(
            id=uuid.uuid4(),
            company_id=cid,
            requester_employee_id=hr1_emp.id,
            target_employee_id=peer_emp.id,
            requester_entry_id=hr_entry_id,
            target_entry_id=peer_entry_id,
            requester_shift_date=future_shift_d,
            target_shift_date=future_shift_d,
            requester_shift_id=shift_day.id,
            target_shift_id=shift_eve.id,
            reason="E2E swap request",
            status="PENDING_PEER",
        )
        hist_att = Attendance(
            id=uuid.uuid4(),
            employee_id=hr1_emp.id,
            company_id=cid,
            date=past_d,
            check_in_time=datetime.now(timezone.utc) - timedelta(days=5, hours=8),
            check_out_time=datetime.now(timezone.utc) - timedelta(days=5),
            status="Present",
            attendance_state="CHECKED_OUT",
        )
        db.add_all([rotation, change_req, swap_req, hist_att])
        await db.commit()

        for u in (hr1_u, hr2_u, exec1_u, exec2_u, peer_u):
            await invalidate_auth_active_cache(u.id, cid)

        payload = {
            "company_id": str(cid),
            "password": PASSWORD,
            "hr1": {"email": hr1_u.email, "user_id": str(hr1_u.id), "emp_id": str(hr1_emp.id), "name": "Priya HR"},
            "hr2": {"email": hr2_u.email, "user_id": str(hr2_u.id), "emp_id": str(hr2_emp.id), "name": "Rohan HR"},
            "exec1": {"email": exec1_u.email, "user_id": str(exec1_u.id), "emp_id": str(exec1_emp.id), "name": "Vikram CEO"},
            "exec2": {"email": exec2_u.email, "user_id": str(exec2_u.id), "emp_id": str(exec2_emp.id), "name": "Ananya COO"},
            "dates": {
                "approve": d_approve.isoformat(),
                "reject": d_reject.isoformat(),
                "reassign": d_reassign.isoformat(),
            },
            "roster": {
                "hr_entry_id": str(hr_entry_id),
                "open_assign_id": str(open_assign.id),
                "weekly_off_id": str(weekly_off.id),
                "rotation_id": str(rotation.id),
                "change_req_id": str(change_req.id),
                "swap_req_id": str(swap_req.id),
                "hist_att_id": str(hist_att.id),
            },
        }
        print(json.dumps(payload))
    await engine.dispose()


async def verify(state_path: str) -> None:
    state = json.loads(Path(state_path).read_text(encoding="utf-8-sig"))
    cid = uuid.UUID(state["company_id"])
    hr1_emp = uuid.UUID(state["hr1"]["emp_id"])
    hr1_u = uuid.UUID(state["hr1"]["user_id"])
    exec1_u = uuid.UUID(state["exec1"]["user_id"])
    exec1_emp = uuid.UUID(state["exec1"]["emp_id"])
    exec2_u = uuid.UUID(state["exec2"]["user_id"])
    exec2_emp = uuid.UUID(state["exec2"]["emp_id"])
    d_approve = date.fromisoformat(state["dates"]["approve"])
    d_reject = date.fromisoformat(state["dates"]["reject"])
    d_reassign = date.fromisoformat(state["dates"]["reassign"])
    roster = state["roster"]

    async with AsyncSessionLocal() as db:
        leaves = list(
            (await db.execute(select(LeaveRequest).where(LeaveRequest.employee_id == hr1_emp)))
            .scalars()
            .all()
        )
        by_date = {lv.start_date: lv for lv in leaves}
        lv_app = by_date[d_approve]
        lv_rej = by_date[d_reject]
        lv_rea = by_date[d_reassign]

        assert lv_app.status == "APPROVED", lv_app.status
        assert lv_app.reviewed_by_id == exec1_u
        assert lv_rej.status == "REJECTED", lv_rej.status
        assert lv_rej.rejection_reason == "Critical board review"
        assert lv_rea.status == "PENDING", lv_rea.status
        assert lv_rea.assigned_approver_id == exec2_emp

        # Leave balance deducted EXACTLY ONCE (1.0 day for approved leave)
        pol = (
            await db.execute(
                select(EmployeeLeavePolicy).where(
                    EmployeeLeavePolicy.employee_id == hr1_emp,
                    EmployeeLeavePolicy.leave_type == "Casual Leave",
                )
            )
        ).scalar_one()
        assert pol.used_days == Decimal("1.0"), f"Expected 1.0 used_days, got {pol.used_days}"

        txns = list(
            (
                await db.execute(
                    select(LeaveBalanceTransaction).where(
                        LeaveBalanceTransaction.leave_request_id == lv_app.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(txns) == 1

        # Attendance synchronized for approved leave date
        att_leave = (
            await db.execute(
                select(Attendance).where(
                    Attendance.employee_id == hr1_emp,
                    Attendance.date == d_approve,
                )
            )
        ).scalar_one_or_none()
        assert att_leave is not None, "Approved leave attendance row missing"
        assert att_leave.leave_request_id == lv_app.id
        assert att_leave.status == "Casual Leave"

        # Notifications verified
        notifs = list(
            (await db.execute(select(UserNotification).where(UserNotification.company_id == cid)))
            .scalars()
            .all()
        )
        hr_bodies = {n.body for n in notifs if n.recipient_id == hr1_u}
        assert "Your leave request has been approved by Vikram CEO." in hr_bodies, hr_bodies
        assert (
            "Your leave request has been rejected by Vikram CEO. Reason: Critical board review."
            in hr_bodies
        ), hr_bodies
        assert any(
            n.recipient_id == exec1_u and f"requestId={lv_app.id}" in (n.link or "")
            for n in notifs
        )
        assert any(
            n.recipient_id == exec2_u and f"requestId={lv_rea.id}" in (n.link or "")
            for n in notifs
        )

        # Reassignment audit record verified
        reas = list(
            (
                await db.execute(
                    select(LeaveApproverReassignment).where(
                        LeaveApproverReassignment.leave_request_id == lv_rea.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(reas) == 1
        assert reas[0].previous_executive_id == exec1_emp
        assert reas[0].new_executive_id == exec2_emp

        # ALL future roster rows and past attendance history MUST be preserved untouched!
        entry = await db.get(ShiftPlanEntry, uuid.UUID(roster["hr_entry_id"]))
        assert entry is not None and entry.cancelled_at is None and entry.is_published_active is True

        open_asg = await db.get(EmployeeShiftAssignment, uuid.UUID(roster["open_assign_id"]))
        assert open_asg is not None and open_asg.effective_to is None

        woff = await db.get(EmployeeWeeklyOffSchedule, uuid.UUID(roster["weekly_off_id"]))
        assert woff is not None and woff.is_active is True and woff.effective_to is None

        rot = await db.get(ShiftRotationAssignment, uuid.UUID(roster["rotation_id"]))
        assert rot is not None and rot.is_active is True and rot.end_date is None

        chg = await db.get(ShiftChangeRequest, uuid.UUID(roster["change_req_id"]))
        assert chg is not None and chg.status == "PENDING"

        swp = await db.get(ShiftSwapRequest, uuid.UUID(roster["swap_req_id"]))
        assert swp is not None and swp.status == "PENDING_PEER"

        hist_att = await db.get(Attendance, uuid.UUID(roster["hist_att_id"]))
        assert hist_att is not None and hist_att.status == "Present"

        print(
            json.dumps(
                {
                    "ok": True,
                    "approve_leave_id": str(lv_app.id),
                    "reject_leave_id": str(lv_rej.id),
                    "reassign_leave_id": str(lv_rea.id),
                    "used_days": str(pol.used_days),
                    "notifications_count": len(notifs),
                    "reassignments_count": len(reas),
                    "rosters_preserved": True,
                }
            )
        )
    await engine.dispose()


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "seed":
        asyncio.run(seed())
    elif cmd == "verify":
        asyncio.run(verify(sys.argv[2]))
    else:
        raise SystemExit(f"Unknown command: {cmd}")
