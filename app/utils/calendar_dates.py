"""Calendar date arithmetic shared by employee lifecycle calculations."""

from calendar import monthrange
from datetime import date


def add_calendar_months(start: date, months: int) -> date:
    """Add whole calendar months, clamping the day to the target month's end."""
    if not isinstance(months, int) or isinstance(months, bool) or months < 0:
        raise ValueError("months must be a non-negative integer")
    month_index = start.year * 12 + start.month - 1 + months
    year, zero_based_month = divmod(month_index, 12)
    month = zero_based_month + 1
    return date(year, month, min(start.day, monthrange(year, month)[1]))
