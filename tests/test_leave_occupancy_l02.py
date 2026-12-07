"""Fast checks for the date/half-day semantics mirrored by the PG constraint."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.repositories.leave_repository import LeaveRepository


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "existing_kind,new_kind,overlaps",
    [
        ("FIRST_HALF", "SECOND_HALF", False),
        ("SECOND_HALF", "FIRST_HALF", False),
        ("FIRST_HALF", "FIRST_HALF", True),
        ("HALF_DAY", "FIRST_HALF", True),
        ("FULL_DAY", "SECOND_HALF", True),
        ("SECOND_HALF", "FULL_DAY", True),
    ],
)
async def test_half_day_occupancy(existing_kind, new_kind, overlaps):
    session = AsyncMock()
    result = MagicMock()
    day = date(2027, 1, 4)
    result.__iter__.return_value = iter([
        SimpleNamespace(start_date=day, end_date=day, duration_type=existing_kind)
    ])
    session.execute.return_value = result
    assert await LeaveRepository(session).check_leave_overlap(
        uuid4(), day, day, duration_type=new_kind
    ) is overlaps
