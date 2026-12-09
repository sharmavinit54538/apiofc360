"""Regression checks for inclusive and open-ended request intervals."""

from datetime import date

from app.attendance.services.shift_management_service import _month_intersects_interval, _ranges_overlap


def test_pending_permanent_request_covers_future_dates():
    assert _ranges_overlap(date(2027, 1, 1), None, date(2027, 2, 1), date(2027, 2, 3))
    assert _ranges_overlap(date(2027, 1, 1), None, date(2027, 3, 1), None)


def test_pending_temporary_request_boundaries():
    assert _ranges_overlap(date(2027, 1, 1), date(2027, 1, 10), date(2027, 1, 10), None)
    assert not _ranges_overlap(date(2027, 1, 1), date(2027, 1, 10), date(2027, 1, 11), None)


def test_finalized_month_intersection_across_year_boundary():
    assert _month_intersects_interval(2026, 12, date(2026, 11, 20), date(2027, 1, 5))
    assert not _month_intersects_interval(2026, 10, date(2026, 11, 20), date(2027, 1, 5))
    assert _month_intersects_interval(2027, 2, date(2027, 1, 1), None)
