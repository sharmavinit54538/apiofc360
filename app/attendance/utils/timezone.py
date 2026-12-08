"""Timezone utilities for company-aware and work-location-aware attendance operations.

Provides:
- Organization and work-location / branch IANA timezone resolution with TTL cache.
- Safe UTC conversions and DST-proof elapsed-time calculations (always converting
  aware datetimes to UTC before subtracting so spring-forward/fall-back transitions
  produce exact elapsed durations).
"""

from __future__ import annotations

import logging
import time as time_module
from datetime import date, datetime, time, timedelta, timezone, UTC
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.models.office_location import OfficeLocation
from app.core.config import settings
from app.models.company import Branch, Company
from app.models.onboarding import CompanySettings

logger = logging.getLogger(__name__)

_company_tz_cache: dict[str, tuple[ZoneInfo, float]] = {}
_TZ_CACHE_TTL_SECONDS = 300  # 5 minutes


def _cache_key(company_id: str) -> str:
    return str(company_id)


def _safe_zoneinfo(tz_str: str | None, *, label: str = "company") -> ZoneInfo | None:
    if not tz_str or not str(tz_str).strip():
        return None
    try:
        return ZoneInfo(str(tz_str).strip())
    except ZoneInfoNotFoundError:
        logger.warning("Invalid %s timezone '%s'; falling back.", label, tz_str)
        return None


async def get_company_tz(db: AsyncSession, company_id: str) -> ZoneInfo:
    """Get the company's configured timezone as a ZoneInfo object."""
    cache_key = _cache_key(company_id)
    now = time_module.time()

    if cache_key in _company_tz_cache:
        tz, expiry = _company_tz_cache[cache_key]
        if now < expiry:
            return tz

    stmt = select(CompanySettings.timezone).where(CompanySettings.company_id == company_id)
    tz_str = (await db.execute(stmt)).scalar_one_or_none()

    if not tz_str:
        tz_str = (await db.execute(select(Company.timezone).where(Company.id == company_id))).scalar_one_or_none()

    tz = _safe_zoneinfo(tz_str, label=f"company {company_id}")
    if tz is None:
        tz = ZoneInfo(settings.ATTENDANCE_DEFAULT_TIMEZONE)

    _company_tz_cache[cache_key] = (tz, now + _TZ_CACHE_TTL_SECONDS)
    return tz


async def get_employee_tz(
    db: AsyncSession,
    employee: Any,
    fallback_company_tz: Optional[ZoneInfo] = None,
) -> ZoneInfo:
    """Resolve authoritative IANA timezone for an employee.

    Precedence:
    1. Explicit `Employee.timezone` override.
    2. Active `OfficeLocation.timezone` matching `employee.work_location` (company-scoped).
    3. Active `Branch.timezone` matching `employee.branch_id` or `employee.branch` (company-scoped).
    4. Organization timezone (`CompanySettings.timezone` -> `Company.timezone` -> default).
    """
    emp_tz_str = (getattr(employee, "timezone", None) or "").strip()
    if emp_tz_str:
        parsed_emp_tz = _safe_zoneinfo(emp_tz_str, label=f"employee '{getattr(employee, 'id', '')}'")
        if parsed_emp_tz is not None:
            return parsed_emp_tz

    company_id = getattr(employee, "company_id", None)
    work_location = (getattr(employee, "work_location", None) or "").strip()
    branch_id = getattr(employee, "branch_id", None)
    branch_name = (getattr(employee, "branch", None) or "").strip()

    if company_id and work_location:
        loc_low = work_location.lower()
        try:
            async with db.begin_nested():
                loc_tz = (
                    await db.execute(
                        select(OfficeLocation.timezone).where(
                            and_(
                                OfficeLocation.company_id == company_id,
                                OfficeLocation.is_active == True,  # noqa: E712
                                OfficeLocation.timezone.is_not(None),
                                or_(
                                    func.lower(func.trim(OfficeLocation.name)) == loc_low,
                                    func.lower(func.trim(OfficeLocation.branch)) == loc_low,
                                ),
                            )
                        )
                    )
                ).scalars().first()
            parsed_loc_tz = _safe_zoneinfo(loc_tz, label=f"work_location '{work_location}'")
            if parsed_loc_tz is not None:
                return parsed_loc_tz
        except Exception:
            pass

    if company_id and (branch_id is not None or branch_name):
        branch_conds = [Branch.company_id == company_id, Branch.is_active == True, Branch.timezone.is_not(None)]  # noqa: E712
        if branch_id is not None:
            branch_conds.append(Branch.id == branch_id)
        else:
            b_low = branch_name.lower()
            branch_conds.append(
                or_(
                    func.lower(func.trim(Branch.name)) == b_low,
                    func.lower(func.trim(Branch.code)) == b_low,
                )
            )
        try:
            async with db.begin_nested():
                br_tz = (await db.execute(select(Branch.timezone).where(and_(*branch_conds)))).scalars().first()
            parsed_br_tz = _safe_zoneinfo(br_tz, label=f"branch '{branch_name or branch_id}'")
            if parsed_br_tz is not None:
                return parsed_br_tz
        except Exception:
            pass

    if fallback_company_tz is not None:
        return fallback_company_tz
    if company_id is not None:
        return await get_company_tz(db, str(company_id))
    return ZoneInfo(settings.ATTENDANCE_DEFAULT_TIMEZONE)


def invalidate_company_tz(company_id: str) -> None:
    """Invalidate the cached timezone for a company."""
    _company_tz_cache.pop(_cache_key(company_id), None)


def now_utc() -> datetime:
    """Get current UTC time with timezone info."""
    return datetime.now(UTC)


def to_utc(dt: datetime) -> datetime:
    """Normalize an aware or naive datetime to UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def elapsed_seconds(start_dt: datetime, end_dt: datetime) -> float:
    """Compute true elapsed seconds across DST boundaries by subtracting in UTC."""
    return (to_utc(end_dt) - to_utc(start_dt)).total_seconds()


def to_company_local(dt_utc: datetime, tz: ZoneInfo) -> datetime:
    """Convert a UTC datetime to company/location local time."""
    return to_utc(dt_utc).astimezone(tz)


def combine_local(d: date, t: time, tz: ZoneInfo) -> datetime:
    """Combine a date and naive time in `tz`, handling DST gaps cleanly.

    If wall time `t` falls inside a spring-forward gap, advances forward to the
    exact UTC instant corresponding to post-transition local time so round-trips remain valid.
    """
    naive = datetime.combine(d, t)
    candidate = naive.replace(tzinfo=tz, fold=0)
    # Detect spring-forward nonexistent wall-clock time via UTC round-trip
    rt = candidate.astimezone(timezone.utc).astimezone(tz)
    if rt.replace(tzinfo=None) != naive:
        return rt
    return candidate


def company_today(tz: ZoneInfo) -> date:
    """Get today's date in the given company/location timezone."""
    return now_utc().astimezone(tz).date()


def shift_start_datetime(business_date: date, start_time: time, tz: ZoneInfo) -> datetime:
    return combine_local(business_date, start_time, tz)


def shift_end_datetime(
    business_date: date, start_time: time, end_time: time, is_overnight: bool, tz: ZoneInfo
) -> datetime:
    if is_overnight:
        return combine_local(business_date + timedelta(days=1), end_time, tz)
    return combine_local(business_date, end_time, tz)


def checkin_window_start(shift_start: datetime, early_window_mins: int) -> datetime:
    return (to_utc(shift_start) - timedelta(minutes=early_window_mins)).astimezone(shift_start.tzinfo or timezone.utc)


def checkout_window_end(shift_end: datetime, post_shift_window_mins: int) -> datetime:
    return (to_utc(shift_end) + timedelta(minutes=post_shift_window_mins)).astimezone(shift_end.tzinfo or timezone.utc)


def is_time_in_window(check_time: datetime, window_start: datetime, window_end: datetime) -> bool:
    return to_utc(window_start) <= to_utc(check_time) <= to_utc(window_end)
