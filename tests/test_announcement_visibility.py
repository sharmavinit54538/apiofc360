"""Security and lifecycle regression tests for announcement feeds."""

from datetime import date, datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from pydantic import ValidationError

from app.core.exceptions import AppException
from app.schemas.communication import AnnouncementCreate
from app.services.communication_service import CommunicationService


def announcement():
    return SimpleNamespace(
        id=uuid.uuid4(), title="Synthetic notice", description="Test body",
        category="General", priority="MEDIUM", department=None, branch=None,
        visibility="ALL_EMPLOYEES", target_role=None, target_designation=None,
        target_employee_ids=None, publish_date=date.today() + timedelta(days=2),
        expiry_date=None, is_pinned=False, status="PUBLISHED",
        created_by=uuid.uuid4(), created_at=datetime.now(timezone.utc),
        creator=SimpleNamespace(name="Test Author"), reads=[],
    )


def test_invalid_publication_window_and_missing_audience_are_rejected():
    with pytest.raises(ValidationError):
        AnnouncementCreate(title="x", description="x", publish_date=date(2030, 1, 2), expiry_date=date(2030, 1, 1))
    with pytest.raises(ValidationError):
        AnnouncementCreate(title="x", description="x", visibility="CUSTOM")


@pytest.mark.asyncio
async def test_publish_keeps_scheduled_date():
    item = announcement()
    repo = SimpleNamespace(
        get_announcement_by_id=AsyncMock(return_value=item),
        update_announcement=AsyncMock(), create_audit_log=AsyncMock(),
    )
    session = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
    service = CommunicationService(session=session, repo=repo)
    await service.publish_announcement(uuid.uuid4(), uuid.uuid4(), item.id)
    repo.update_announcement.assert_awaited_once_with(item.id, status="PUBLISHED")


@pytest.mark.asyncio
async def test_unauthorized_detail_does_not_mark_read():
    item = announcement()
    repo = SimpleNamespace(
        get_announcement_by_id=AsyncMock(return_value=item),
        list_announcements=AsyncMock(return_value=[]),
        mark_announcement_read=AsyncMock(),
    )
    session = SimpleNamespace(commit=AsyncMock())
    service = CommunicationService(session=session, repo=repo)
    with pytest.raises(AppException):
        await service.get_announcement(uuid.uuid4(), uuid.uuid4(), item.id)
    repo.mark_announcement_read.assert_not_awaited()
