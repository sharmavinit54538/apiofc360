"""Regression tests ensuring EmployeeService.update_employee() only runs future roster cleanup
on actual deactivation, termination, or exit transitions — never on ordinary profile edits.

Runs strictly against an isolated test database (never equnixsphere_prod).
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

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

from app.attendance.models.attendance import Attendance  # noqa: E402
from app.db.database import AsyncSessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import invalidate_auth_active_cache  # noqa: E402
from app.models.company import Company  # noqa: E402
from app.models.department import Department  # noqa: E402
from app.models.employee import Employee  # noqa: E402
from app.models.roster_domain import (  # noqa: E402
    EmployeeWeeklyOffSchedule,
    ShiftRotationAssignment,
    ShiftRotationPattern,
    ShiftSwapRequest,
)
from app.models.shift import EmployeeShiftAssignment, Shift, ShiftChangeRequest  # noqa: E402
from app.models.shift_plan import (  # noqa: E402
    EntryApprovalStatus,
    ShiftPlan,
    ShiftPlanEntry,
    ShiftPlanSource,
    ShiftPlanStatus,
    ShiftType,
)
from app.models.user import User  # noqa: E402
from app.schemas.employee.profile import EmployeeResponse  # noqa: E402
from app.utils.jwt import create_access_token  # noqa: E402


def _phone(seed: int) -> str:
    return f"9{(uuid.uuid4().int + seed) % 10**9:09d}"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _seed_employee_with_future_rosters() -> dict:
    today = date.today()
    future_d1 = today + timedelta(days=10)
    future_d2 = today + timedelta(days=12)
    past_d = today - timedelta(days=5)

    async with AsyncSessionLocal() as db:
        cid = uuid.uuid4()
        db.add(Company(id=cid, name=f"RosterHard-{cid.hex[:6]}"))
        await db.flush()

        dept_a = Department(
            id=uuid.uuid4(),
            company_id=cid,
            department_code=f"DA{cid.hex[:4].upper()}",
            department_name="Human Resources",
            normalized_code=f"da{cid.hex[:4]}",
            normalized_name="human resources",
            location="HQ",
            status="ACTIVE",
        )
        dept_b = Department(
            id=uuid.uuid4(),
            company_id=cid,
            department_code=f"DB{cid.hex[:4].upper()}",
            department_name="People Operations",
            normalized_code=f"db{cid.hex[:4]}",
            normalized_name="people operations",
            location="HQ",
            status="ACTIVE",
        )
        db.add_all([dept_a, dept_b])
        await db.flush()

        def _user(name: str, role: str, seed: int) -> User:
            return User(
                id=uuid.uuid4(),
                company_id=cid,
                name=name,
                email=f"{role}_{seed}_{cid.hex[:6]}@test.local",
                phone=_phone(seed),
                password_hash="x",
                role=role,
                is_active=True,
                is_verified=True,
                account_status="ACTIVE",
            )

        hr_u = _user("HR One", "hr_admin", 1)
        exec1_u = _user("Exec One", "executive", 2)
        exec2_u = _user("Exec Two", "executive", 3)
        peer_u = _user("Peer Emp", "employee", 4)
        db.add_all([hr_u, exec1_u, exec2_u, peer_u])
        await db.flush()

        def _emp(u: User, prefix: str, first: str, last: str, designation: str, rm_id=None) -> Employee:
            return Employee(
                id=uuid.uuid4(),
                user_id=u.id,
                company_id=cid,
                employee_id=f"{prefix}{cid.hex[:4].upper()}",
                first_name=first,
                last_name=last,
                personal_email=u.email,
                company_email=u.email,
                phone=u.phone,
                department=dept_a.department_name,
                department_id=dept_a.id,
                designation=designation,
                role=u.role,
                reporting_manager_id=rm_id,
                manager_id=rm_id,
                joining_date=date(2023, 1, 1),
                status="ACTIVE",
                employment_status="ACTIVE",
                is_active=True,
                is_deleted=False,
            )

        exec1 = _emp(exec1_u, "EX1", "Exec", "One", "CEO")
        exec2 = _emp(exec2_u, "EX2", "Exec", "Two", "COO")
        peer = _emp(peer_u, "PER", "Peer", "Emp", "Coordinator")
        db.add_all([exec1, exec2, peer])
        await db.flush()

        hr_emp = _emp(hr_u, "HRA", "HR", "One", "HR Lead", rm_id=exec1.id)
        db.add(hr_emp)
        await db.flush()

        shift_day = Shift(
            id=uuid.uuid4(),
            company_id=cid,
            code=f"DY{cid.hex[:4].upper()}",
            name="General Day",
            start_time=time(9, 0),
            end_time=time(18, 0),
            duration_minutes=540,
            work_hours=9.0,
            is_active=True,
        )
        shift_eve = Shift(
            id=uuid.uuid4(),
            company_id=cid,
            code=f"EV{cid.hex[:4].upper()}",
            name="Evening Shift",
            start_time=time(14, 0),
            end_time=time(23, 0),
            duration_minutes=540,
            work_hours=9.0,
            is_active=True,
        )
        db.add_all([shift_day, shift_eve])
        await db.flush()

        plan = ShiftPlan(
            id=uuid.uuid4(),
            company_id=cid,
            department=dept_a.department_name,
            department_id=dept_a.id,
            plan_type="WEEKLY",
            period_start=today,
            period_end=today + timedelta(days=30),
            status=ShiftPlanStatus.PUBLISHED,
            source=ShiftPlanSource.MANUAL,
        )
        db.add(plan)
        await db.flush()

        hr_entry = ShiftPlanEntry(
            id=uuid.uuid4(),
            plan_id=plan.id,
            company_id=cid,
            employee_id=hr_emp.id,
            shift_date=future_d1,
            shift_type=ShiftType.DAY,
            shift_id=shift_day.id,
            approval_status=EntryApprovalStatus.APPROVED,
            is_published_active=True,
        )
        peer_entry = ShiftPlanEntry(
            id=uuid.uuid4(),
            plan_id=plan.id,
            company_id=cid,
            employee_id=peer.id,
            shift_date=future_d1,
            shift_type=ShiftType.EVENING,
            shift_id=shift_eve.id,
            approval_status=EntryApprovalStatus.APPROVED,
            is_published_active=True,
        )
        db.add_all([hr_entry, peer_entry])
        await db.flush()
        hr_entry_id = hr_entry.id
        peer_entry_id = peer_entry.id

        open_assign = EmployeeShiftAssignment(
            id=uuid.uuid4(),
            company_id=cid,
            employee_id=hr_emp.id,
            shift_id=shift_day.id,
            effective_from=today - timedelta(days=10),
            effective_to=None,
            is_temporary=False,
        )
        future_assign = EmployeeShiftAssignment(
            id=uuid.uuid4(),
            company_id=cid,
            employee_id=hr_emp.id,
            shift_id=shift_eve.id,
            effective_from=future_d2,
            effective_to=future_d2 + timedelta(days=3),
            is_temporary=True,
        )
        db.add_all([open_assign, future_assign])

        weekly_off = EmployeeWeeklyOffSchedule(
            id=uuid.uuid4(),
            company_id=cid,
            employee_id=hr_emp.id,
            effective_from=today - timedelta(days=10),
            effective_to=None,
            pattern_type="FIXED",
            weekly_off_days=[5, 6],
            is_active=True,
        )
        db.add(weekly_off)

        pattern = ShiftRotationPattern(
            id=uuid.uuid4(),
            company_id=cid,
            name="Day/Evening Cycle",
            code=f"RT{cid.hex[:4].upper()}",
            rotation_type="WEEKLY",
            cycle_length_days=14,
            sequence_json=[{"days": 7, "shift_id": str(shift_day.id)}],
            is_active=True,
        )
        db.add(pattern)
        await db.flush()

        rotation = ShiftRotationAssignment(
            id=uuid.uuid4(),
            company_id=cid,
            pattern_id=pattern.id,
            employee_id=hr_emp.id,
            start_date=today - timedelta(days=7),
            end_date=None,
            is_active=True,
        )
        db.add(rotation)

        change_req = ShiftChangeRequest(
            id=uuid.uuid4(),
            company_id=cid,
            employee_id=hr_emp.id,
            current_shift_id=shift_day.id,
            requested_shift_id=shift_eve.id,
            effective_date=future_d1,
            reason="Family commitment",
            status="PENDING",
        )
        swap_req = ShiftSwapRequest(
            id=uuid.uuid4(),
            company_id=cid,
            requester_employee_id=hr_emp.id,
            target_employee_id=peer.id,
            requester_entry_id=hr_entry_id,
            target_entry_id=peer_entry_id,
            requester_shift_date=future_d1,
            target_shift_date=future_d1,
            requester_shift_id=shift_day.id,
            target_shift_id=shift_eve.id,
            reason="Mutual shift swap",
            status="PENDING_PEER",
        )
        db.add_all([change_req, swap_req])

        hist_att = Attendance(
            id=uuid.uuid4(),
            employee_id=hr_emp.id,
            company_id=cid,
            date=past_d,
            check_in_time=datetime.now(timezone.utc) - timedelta(days=5, hours=8),
            check_out_time=datetime.now(timezone.utc) - timedelta(days=5),
            status="Present",
            attendance_state="CHECKED_OUT",
        )
        db.add(hist_att)
        await db.commit()

        for u in (hr_u, exec1_u, exec2_u, peer_u):
            await invalidate_auth_active_cache(u.id, cid)

        return {
            "company_id": cid,
            "dept_b_name": dept_b.department_name,
            "hr_emp": hr_emp.id,
            "hr_token": create_access_token(hr_u.id, "hr_admin", cid),
            "exec1_emp": exec1.id,
            "exec2_emp": exec2.id,
            "hr_entry_id": hr_entry_id,
            "open_assign_id": open_assign.id,
            "future_assign_id": future_assign.id,
            "weekly_off_id": weekly_off.id,
            "rotation_id": rotation.id,
            "change_req_id": change_req.id,
            "swap_req_id": swap_req.id,
            "hist_att_id": hist_att.id,
        }


def test_employee_response_has_no_duplicate_reporting_manager_id():
    profile_path = Path("app/schemas/employee/profile.py")
    lines = [
        ln.strip()
        for ln in profile_path.read_text(encoding="utf-8").splitlines()
        if ln.strip().startswith("reporting_manager_id:")
    ]
    assert len(lines) == 1, f"Expected single reporting_manager_id declaration, got: {lines}"
    assert "reporting_manager_id" in EmployeeResponse.model_fields


@pytest.mark.asyncio
async def test_profile_and_executive_updates_preserve_all_future_rosters_and_history():
    fx = await _seed_employee_with_future_rosters()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1) Change Reporting Executive
        r1 = await client.patch(
            f"/api/v1/employees/{fx['hr_emp']}",
            json={"reporting_manager_id": str(fx["exec2_emp"])},
            headers=_auth(fx["hr_token"]),
        )
        assert r1.status_code == 200, r1.text

        # 2) Change designation, email, department, and phone
        r2 = await client.patch(
            f"/api/v1/employees/{fx['hr_emp']}",
            json={
                "designation": "VP People Operations",
                "company_email": f"updated_{uuid.uuid4().hex[:6]}@test.local",
                "department": fx["dept_b_name"],
                "alternate_phone": "9876543210",
            },
            headers=_auth(fx["hr_token"]),
        )
        assert r2.status_code == 200, r2.text

    # Every single future shift, weekly off, rotation, swap, change request, and attendance row must be intact
    async with AsyncSessionLocal() as db:
        entry = await db.get(ShiftPlanEntry, fx["hr_entry_id"])
        assert entry is not None and entry.cancelled_at is None and entry.is_published_active is True

        open_asg = await db.get(EmployeeShiftAssignment, fx["open_assign_id"])
        assert open_asg is not None and open_asg.effective_to is None

        fut_asg = await db.get(EmployeeShiftAssignment, fx["future_assign_id"])
        assert fut_asg is not None

        woff = await db.get(EmployeeWeeklyOffSchedule, fx["weekly_off_id"])
        assert woff is not None and woff.is_active is True and woff.effective_to is None

        rot = await db.get(ShiftRotationAssignment, fx["rotation_id"])
        assert rot is not None and rot.is_active is True and rot.end_date is None

        chg = await db.get(ShiftChangeRequest, fx["change_req_id"])
        assert chg is not None and chg.status == "PENDING"

        swp = await db.get(ShiftSwapRequest, fx["swap_req_id"])
        assert swp is not None and swp.status == "PENDING_PEER"

        att = await db.get(Attendance, fx["hist_att_id"])
        assert att is not None and att.status == "Present"


@pytest.mark.asyncio
async def test_termination_and_deactivation_trigger_cleanup_while_preserving_attendance_history():
    fx_term = await _seed_employee_with_future_rosters()
    fx_deact = await _seed_employee_with_future_rosters()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1) Termination via PATCH employment_status="TERMINATED"
        r_term = await client.patch(
            f"/api/v1/employees/{fx_term['hr_emp']}",
            json={"employment_status": "TERMINATED"},
            headers=_auth(fx_term["hr_token"]),
        )
        assert r_term.status_code == 200, r_term.text

        # Follow-up ordinary edit on already-terminated employee must NOT invoke cleanup again
        with patch(
            "app.attendance.services.roster_integration_hooks.cleanup_employee_future_rosters",
            new_callable=AsyncMock,
        ) as mock_cleanup:
            r_noop = await client.patch(
                f"/api/v1/employees/{fx_term['hr_emp']}",
                json={"designation": "Former VP People"},
                headers=_auth(fx_term["hr_token"]),
            )
            assert r_noop.status_code in (200, 401, 403), r_noop.text
            mock_cleanup.assert_not_awaited()

        # 2) Deactivation via dedicated endpoint
        r_deact = await client.post(
            f"/api/v1/employees/{fx_deact['hr_emp']}/deactivate",
            json={"reason": "Voluntary exit completed"},
            headers=_auth(fx_deact["hr_token"]),
        )
        assert r_deact.status_code == 200, r_deact.text

    for label, fx in (("terminated", fx_term), ("deactivated", fx_deact)):
        async with AsyncSessionLocal() as db:
            entry = await db.get(ShiftPlanEntry, fx["hr_entry_id"])
            assert entry is not None and entry.cancelled_at is not None, f"{label} entry not cancelled"
            assert entry.is_published_active is False

            fut_asg = await db.get(EmployeeShiftAssignment, fx["future_assign_id"])
            assert fut_asg is None, f"{label} future assignment not removed"

            open_asg = await db.get(EmployeeShiftAssignment, fx["open_assign_id"])
            assert open_asg is not None and open_asg.effective_to is not None, f"{label} open assignment not capped"

            woff = await db.get(EmployeeWeeklyOffSchedule, fx["weekly_off_id"])
            assert woff is not None and woff.effective_to is not None, f"{label} weekly off not capped"

            rot = await db.get(ShiftRotationAssignment, fx["rotation_id"])
            assert rot is not None and rot.end_date is not None, f"{label} rotation not capped"

            chg = await db.get(ShiftChangeRequest, fx["change_req_id"])
            assert chg is not None and chg.status == "CANCELLED", f"{label} change request not cancelled"

            swp = await db.get(ShiftSwapRequest, fx["swap_req_id"])
            assert swp is not None and swp.status == "CANCELLED", f"{label} swap request not cancelled"

            # Attendance history is NEVER deleted or altered
            att = await db.get(Attendance, fx["hist_att_id"])
            assert att is not None and att.status == "Present", f"{label} attendance history altered"


@pytest.mark.asyncio
async def test_shift_plan_orm_full_lifecycle_without_sql_casts():
    """Verify real SQLAlchemy ORM inserts, queries, and updates across ALL ShiftPlan ENUM values
    (creation, approval, publishing, assignment, rotation, cancellation, locking, archiving).
    """
    fx = await _seed_employee_with_future_rosters()
    today = date.today()
    d_new = today + timedelta(days=20)

    async with AsyncSessionLocal() as db:
        ai_plan = ShiftPlan(
            id=uuid.uuid4(),
            company_id=fx["company_id"],
            department="Human Resources",
            plan_type="WEEKLY",
            period_start=d_new,
            period_end=d_new + timedelta(days=6),
            status=ShiftPlanStatus.DRAFT,
            source=ShiftPlanSource.AI,
        )
        db.add(ai_plan)
        await db.flush()

        entry = ShiftPlanEntry(
            id=uuid.uuid4(),
            plan_id=ai_plan.id,
            company_id=fx["company_id"],
            employee_id=fx["hr_emp"],
            shift_date=d_new,
            shift_type=ShiftType.MORNING,
            approval_status=EntryApprovalStatus.PENDING,
            is_published_active=False,
        )
        db.add(entry)
        await db.commit()
        ai_plan_id = ai_plan.id
        entry_id = entry.id

    for next_status in (
        ShiftPlanStatus.SUBMITTED,
        ShiftPlanStatus.APPROVED,
        ShiftPlanStatus.PUBLISHED,
        ShiftPlanStatus.REVISED,
        ShiftPlanStatus.LOCKED,
        ShiftPlanStatus.ARCHIVED,
    ):
        async with AsyncSessionLocal() as db:
            p = await db.get(ShiftPlan, ai_plan_id)
            assert p is not None
            p.status = next_status
            if next_status == ShiftPlanStatus.PUBLISHED:
                e = await db.get(ShiftPlanEntry, entry_id)
                assert e is not None
                e.approval_status = EntryApprovalStatus.APPROVED
                e.shift_type = ShiftType.LEAVE
                e.is_published_active = True
            elif next_status == ShiftPlanStatus.ARCHIVED:
                e = await db.get(ShiftPlanEntry, entry_id)
                assert e is not None
                e.approval_status = EntryApprovalStatus.REJECTED
                e.is_published_active = False
                e.cancelled_at = datetime.now(timezone.utc)
            await db.commit()

        async with AsyncSessionLocal() as db:
            p_check = (
                await db.execute(
                    select(ShiftPlan).where(
                        ShiftPlan.id == ai_plan_id,
                        ShiftPlan.status == next_status,
                        ShiftPlan.source == ShiftPlanSource.AI,
                    )
                )
            ).scalar_one()
            assert p_check.status == next_status
            assert p_check.source == ShiftPlanSource.AI

    async with AsyncSessionLocal() as db:
        e_final = (
            await db.execute(
                select(ShiftPlanEntry).where(
                    ShiftPlanEntry.id == entry_id,
                    ShiftPlanEntry.shift_type == ShiftType.LEAVE,
                    ShiftPlanEntry.approval_status == EntryApprovalStatus.REJECTED,
                )
            )
        ).scalar_one()
        assert e_final.shift_type == ShiftType.LEAVE
        assert e_final.approval_status == EntryApprovalStatus.REJECTED
        assert e_final.cancelled_at is not None

        assert await db.get(EmployeeShiftAssignment, fx["open_assign_id"]) is not None
        assert await db.get(ShiftRotationAssignment, fx["rotation_id"]) is not None
        hist_att = await db.get(Attendance, fx["hist_att_id"])
        assert hist_att is not None and hist_att.status == "Present"
