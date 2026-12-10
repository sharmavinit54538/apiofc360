"""Pydantic v2 schemas for the Smart Activity Feed module."""

from __future__ import annotations

from datetime import datetime
from typing import Any
import uuid

from pydantic import BaseModel, Field


class ActivityFeedItem(BaseModel):
    """Normalized, human-readable, tenant-scoped business activity item."""

    id: uuid.UUID
    company_id: uuid.UUID
    event_type: str
    module: str
    actor_id: uuid.UUID | None = None
    actor_name: str
    actor_role: str | None = None
    target_entity_type: str | None = None
    target_entity_id: str | None = None
    target_display_name: str | None = None
    title: str
    description: str
    severity: str = "info"
    created_at: datetime
    resource_path: str | None = None
    visibility_scope: str = "company"
    metadata: dict[str, Any] = Field(default_factory=dict)


class ActivityFeedPaginationMeta(BaseModel):
    page: int
    limit: int
    total: int
    has_more: bool
    company_timezone: str = "UTC"


class ActivityFeedListResponse(BaseModel):
    items: list[ActivityFeedItem]
    meta: ActivityFeedPaginationMeta
    available_modules: list[str] = Field(default_factory=list)
