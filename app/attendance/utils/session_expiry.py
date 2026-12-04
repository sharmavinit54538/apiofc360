"""Shift-aware attendance session expiry and auto-close helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.attendance.utils.timezone import to_utc

UTC = timezone.utc
DEFAULT_MAX_SHIFT_HOURS = 16
DEFAULT_POST_SHIFT_GRACE_HOURS = 4


def resolve_auto_close_policy(company_settings: dict[str, Any] | None) -> dict[str, Any]:
    """Extract normalized session expiry settings from Company.hr_settings."""
    settings = company_settings or {}
    att_cfg = settings.get("attendance") if isinstance(settings.get("attendance"), dict) else {}

    enabled = att_cfg.get("auto_close_stale_sessions")
    if enabled is None:
        enabled = settings.get("auto_close_stale_sessions", True)

    raw_max_hours = att_cfg.get("max_shift_hours")
    if raw_max_hours is None:
        raw_max_hours = settings.get("max_shift_hours", DEFAULT_MAX_SHIFT_HOURS)
    try:
        max_shift_hours = max(1, min(int(raw_max_hours), 24))
    except (TypeError, ValueError):
        max_shift_hours = DEFAULT_MAX_SHIFT_HOURS

    raw_grace_hours = att_cfg.get("auto_checkout_grace_hours")
    if raw_grace_hours is None:
        raw_grace_hours = settings.get("auto_checkout_grace_hours", DEFAULT_POST_SHIFT_GRACE_HOURS)
    try:
        post_shift_grace_hours = max(0, min(int(raw_grace_hours), 12))
    except (TypeError, ValueError):
        post_shift_grace_hours = DEFAULT_POST_SHIFT_GRACE_HOURS

    return {
        "enabled": bool(enabled),
        "max_shift_hours": max_shift_hours,
        "post_shift_grace_hours": post_shift_grace_hours,
    }


def compute_session_expiry_utc(
    *,
    check_in_time: datetime,
    scheduled_end: Optional[datetime],
    company_tz: Any,
    max_shift_hours: int = DEFAULT_MAX_SHIFT_HOURS,
    post_shift_grace_hours: int = DEFAULT_POST_SHIFT_GRACE_HOURS,
) -> datetime:
    """Compute the UTC timestamp when an open attendance session becomes stale.

    Uses the resolved shift's ``scheduled_end`` (+ configured grace) instead of a
    naive local-midnight date comparison, so overnight shifts remain open across
    00:00 until shift completion + grace.
    """
    check_in_utc = to_utc(check_in_time, company_tz)
    hard_cap_utc = check_in_utc + timedelta(hours=max(1, int(max_shift_hours)))

    if scheduled_end is not None:
        sched_end_utc = to_utc(scheduled_end, company_tz)
        # Ensure late check-ins near/after scheduled_end still get a minimum window
        # (unless hard_cap_utc is shorter).
        grace_window = sched_end_utc + timedelta(hours=max(0, int(post_shift_grace_hours)))
        min_active_window = check_in_utc + timedelta(hours=min(max(1, int(post_shift_grace_hours or 1)), max(1, int(max_shift_hours))))
        expiry_utc = max(grace_window, min_active_window)
        # Allow genuine long shifts + grace, but cap absurd snapshots at max(24h, max_shift_hours + grace)
        abs_cap = check_in_utc + timedelta(hours=max(int(max_shift_hours), 24))
        return min(expiry_utc, abs_cap)

    return hard_cap_utc
