"""Regression test ensuring attendance Employee projections include timezone."""

from __future__ import annotations

import uuid
from datetime import date, time
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.attendance.repositories.attendance_repository import (
    _ATTENDANCE_EMPLOYEE_COLUMNS,
    AttendanceRepository,
)
from app.attendance.services.shift_service import (
    ResolvedShift,
    ShiftService,
    _EffectiveShiftConfig,
)
from app.attendance.utils.timezone import get_employee_tz
from app.models.employee import Employee


def test_build_from_config_or_unassigned_uses_break_duration_mins() -> None:
    """_build_from_config_or_unassigned must pass break_duration_mins to ResolvedShift."""
    svc = ShiftService(db=None)  # type: ignore[arg-type]
    emp = SimpleNamespace(work_location="HQ")
    tz = ZoneInfo("Asia/Kolkata")
    cfg = _EffectiveShiftConfig(
        shift_id=uuid.uuid4(),
        shift_version_id=None,
        code="GEN",
        name="General",
        start_time=time(9, 0),
        end_time=time(18, 0),
        is_overnight=False,
        grace_period_minutes=15,
        break_duration_minutes=45,
        is_night_shift=False,
        night_premium_percent=Decimal("0.00"),
        night_premium_fixed_paise=0,
        working_days=["MON", "TUE", "WED", "THU", "FRI"],
        version_number=1,
    )
    resolved = svc._build_from_config_or_unassigned(
        cfg,
        "employee_shift",
        emp,  # type: ignore[arg-type]
        date(2026, 12, 9),
        tz,
        is_off=False,
        off_reason=None,
        is_holiday=False,
        holiday_name=None,
    )
    assert isinstance(resolved, ResolvedShift)
    assert resolved.break_duration_mins == 45

    comp_settings = SimpleNamespace(
        office_start_time="09:30",
        office_end_time="18:30",
        working_days=["monday", "tuesday", "wednesday", "thursday", "friday"],
    )
    resolved_comp = svc._build_from_config_or_unassigned(
        None,
        "company_settings",
        emp,  # type: ignore[arg-type]
        date(2026, 12, 9),
        tz,
        is_off=False,
        off_reason=None,
        is_holiday=False,
        holiday_name=None,
        comp_settings=comp_settings,  # type: ignore[arg-type]
    )
    assert isinstance(resolved_comp, ResolvedShift)
    assert resolved_comp.source == "company_settings"
    assert resolved_comp.break_duration_mins == 60


def test_attendance_employee_columns_include_timezone() -> None:
    """Employee.timezone must be in _ATTENDANCE_EMPLOYEE_COLUMNS to avoid async lazy-load."""
    assert Employee.timezone in _ATTENDANCE_EMPLOYEE_COLUMNS


@pytest.mark.asyncio
async def test_get_employee_by_user_id_allows_get_employee_tz_without_missing_greenlet() -> None:
    """get_employee_by_user_id + get_employee_tz must not trigger MissingGreenlet."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    user_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    company_id = uuid.uuid4()

    async with engine.begin() as conn:
        await conn.execute(
            text(
                """
                CREATE TABLE employees (
                    id TEXT PRIMARY KEY,
                    company_id TEXT,
                    user_id TEXT,
                    employee_id TEXT,
                    first_name TEXT,
                    last_name TEXT,
                    profile_photo_url TEXT,
                    department TEXT,
                    department_id TEXT,
                    designation TEXT,
                    branch TEXT,
                    branch_id TEXT,
                    work_location TEXT,
                    timezone TEXT,
                    state_code TEXT,
                    work_mode TEXT,
                    shift TEXT,
                    shift_id TEXT,
                    status TEXT,
                    employment_status TEXT,
                    joining_date DATE,
                    deactivated_at DATETIME,
                    role_metadata TEXT,
                    is_active BOOLEAN,
                    is_deleted BOOLEAN,
                    manager_id TEXT,
                    reporting_manager_id TEXT,
                    is_face_enrolled BOOLEAN,
                    face_embedding TEXT,
                    face_enrolled_at DATETIME,
                    verification_status TEXT
                )
                """
            )
        )
        await conn.execute(
            text(
                """
                INSERT INTO employees (
                    id, company_id, user_id, employee_id, first_name, last_name,
                    department, designation, is_active, is_deleted, timezone
                ) VALUES (
                    :id, :company_id, :user_id, 'EMP-001', 'Test', 'User',
                    'Engineering', 'Developer', 1, 0, 'America/New_York'
                )
                """
            ),
            {"id": emp_id.hex, "company_id": company_id.hex, "user_id": user_id.hex},
        )

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as db:
            repo = AttendanceRepository(db)
            employee = await repo.get_employee_by_user_id(user_id)
            assert employee is not None
            tz = await get_employee_tz(
                db,
                employee,
                fallback_company_tz=ZoneInfo("Asia/Kolkata"),
            )
            assert str(tz) == "America/New_York"
    finally:
        await engine.dispose()
