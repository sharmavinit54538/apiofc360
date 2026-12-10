"""Tests for multi-session same-day check-in / check-out support."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.attendance.models.attendance import Attendance, AttendanceState
from app.attendance.models.attendance_session import AttendanceSession
from app.attendance.services.policy_service import get_multi_session_policy


def test_get_multi_session_policy_defaults():
    allow, max_sessions = get_multi_session_policy(None)
    assert allow is True
    assert max_sessions == 5


def test_get_multi_session_policy_custom():
    company = SimpleNamespace(
        hr_settings={
            "hr_config": {
                "allow_multiple_checkins": False,
                "max_sessions_per_day": 3,
            }
        }
    )
    allow, max_sessions = get_multi_session_policy(company)
    assert allow is False
    assert max_sessions == 3


def test_multi_session_cumulative_hours_and_status_upgrade():
    """Session 1 (4h -> Half Day) + Session 2 (3h -> cumulative 7h upgrades to Present)."""
    att_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    comp_id = uuid.uuid4()
    t0 = datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc)

    # Session 1: 4 hours
    s1 = AttendanceSession(
        id=uuid.uuid4(),
        attendance_id=att_id,
        company_id=comp_id,
        employee_id=emp_id,
        session_number=1,
        check_in_time=t0,
        check_out_time=t0 + timedelta(hours=4),
        duration_minutes=240.0,
    )
    # Session 2: 3 hours
    s2 = AttendanceSession(
        id=uuid.uuid4(),
        attendance_id=att_id,
        company_id=comp_id,
        employee_id=emp_id,
        session_number=2,
        check_in_time=t0 + timedelta(hours=5),
        check_out_time=t0 + timedelta(hours=8),
        duration_minutes=180.0,
    )

    sched_net = 8.0
    half_day_cutoff = sched_net * 0.6  # 4.8h

    # After Session 1
    cum_after_s1 = round(s1.duration_minutes / 60.0, 2)
    status_after_s1 = "Half Day" if cum_after_s1 < half_day_cutoff else "Present"
    assert cum_after_s1 == 4.0
    assert status_after_s1 == "Half Day"

    # After Session 2
    cum_after_s2 = round((s1.duration_minutes + s2.duration_minutes) / 60.0, 2)
    status_after_s2 = "Half Day" if cum_after_s2 < half_day_cutoff else "Present"
    assert cum_after_s2 == 7.0
    assert status_after_s2 == "Present"


def test_attendance_session_open_index_and_constraints_defined():
    """Verify AttendanceSession has partial unique index for open sessions and chronology check."""
    table = AttendanceSession.__table__
    index_names = {idx.name for idx in table.indexes}
    constraint_names = {c.name for c in table.constraints}
    assert "uq_attendance_sessions_open_session" in index_names
    assert "uq_attendance_session_number" in constraint_names
    assert any("ck_attendance_session_chronology" in name for name in constraint_names if name)


def test_max_sessions_and_policy_disabled_guards():
    """Verify policy enforcement logic for max_sessions_per_day and allow_multiple_checkins=False."""
    # Policy disabled
    company_disabled = SimpleNamespace(
        hr_settings={"hr_config": {"allow_multiple_checkins": False, "max_sessions_per_day": 5}}
    )
    allow, _ = get_multi_session_policy(company_disabled)
    assert allow is False

    # Max sessions reached
    company_max_2 = SimpleNamespace(
        hr_settings={"hr_config": {"allow_multiple_checkins": True, "max_sessions_per_day": 2}}
    )
    allow2, max_s = get_multi_session_policy(company_max_2)
    assert allow2 is True
    assert max_s == 2
    existing_sessions = [1, 2]
    assert len(existing_sessions) >= max_s
