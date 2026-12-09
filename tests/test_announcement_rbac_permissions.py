"""Endpoint tests for Announcements RBAC, role normalization, and /api/v1/announcements/permissions."""

from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace
import uuid

from fastapi import FastAPI, HTTPException, status
from httpx import ASGITransport, AsyncClient
import pytest

from app.api.announcements import router as announcements_router
from app.api.sidebar import router as sidebar_router
from app.core.announcement_rbac import (
    ANNOUNCEMENT_PERMISSIONS,
    READ_ONLY_ANNOUNCEMENT_PERMISSIONS,
)
from app.core.exceptions import install_exception_handlers
from app.core.security import create_access_token
from app.db.database import get_db_session
from app.schemas.communication import AnnouncementResponse
from app.services.communication_service import get_communication_service

EXPECTED_FULL_PERMS = sorted(ANNOUNCEMENT_PERMISSIONS)
EXPECTED_READ_ONLY_PERMS = sorted(READ_ONLY_ANNOUNCEMENT_PERMISSIONS)


class _FakeScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def scalars(self):
        return self

    def all(self):
        return self._value if isinstance(self._value, list) else []


class _FakeAsyncDB:
    def __init__(self, user: SimpleNamespace | None = None):
        self._user = user

    async def execute(self, stmt):
        return _FakeScalarResult(None)

    async def scalar(self, stmt):
        return self._user


def _sample_announcement(ann_id: uuid.UUID, actor_id: uuid.UUID, company_id: uuid.UUID, status_str: str = "DRAFT") -> AnnouncementResponse:
    now = datetime.now(timezone.utc)
    return AnnouncementResponse(
        id=ann_id,
        company_id=company_id,
        title="Policy Update",
        description="<p>Updated policy details.</p>",
        category="General",
        priority="MEDIUM",
        visibility="ALL_EMPLOYEES",
        publish_date=date.today(),
        is_pinned=False,
        status=status_str,
        created_by=actor_id,
        created_at=now,
    )


class _FakeCommunicationService:
    async def create_announcement(self, actor, payload):
        return _sample_announcement(uuid.uuid4(), actor.user_id, actor.company_id, payload.status or "DRAFT")

    async def update_announcement(self, actor, ann_id, payload):
        return _sample_announcement(ann_id, actor.user_id, actor.company_id, "DRAFT")

    async def publish_announcement(self, actor, ann_id):
        return _sample_announcement(ann_id, actor.user_id, actor.company_id, "PUBLISHED")

    async def archive_announcement(self, actor, ann_id):
        return _sample_announcement(ann_id, actor.user_id, actor.company_id, "ARCHIVED")

    async def delete_announcement(self, actor, ann_id):
        return None


def _build_test_app(role: str, company_id: uuid.UUID | None, user_id: uuid.UUID) -> FastAPI:
    test_app = FastAPI()
    install_exception_handlers(test_app)
    test_app.include_router(announcements_router, prefix="/api/v1")
    test_app.include_router(sidebar_router, prefix="/api/v1")

    fake_user = SimpleNamespace(
        id=user_id,
        company_id=company_id,
        role=role,
        is_deleted=False,
        is_active=True,
        is_verified=True,
        account_status="ACTIVE",
        email="superadmin@ofc360.com" if "super" in role.lower() else "user@acme.in",
    )

    async def _override_db():
        yield _FakeAsyncDB(user=fake_user)

    async def _override_service():
        return _FakeCommunicationService()

    test_app.dependency_overrides[get_db_session] = _override_db
    test_app.dependency_overrides[get_communication_service] = _override_service
    return test_app


def _auth_headers(
    user_id: uuid.UUID,
    role: str,
    company_id: uuid.UUID | None,
    *,
    extra_claims: dict | None = None,
) -> dict[str, str]:
    claims: dict = {"role": role, "type": "access"}
    if company_id is not None:
        claims["company_id"] = str(company_id)
    if extra_claims:
        claims.update(extra_claims)
    token = create_access_token(subject=str(user_id), claims=claims)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "expected_perms"),
    [
        ("hr_admin", EXPECTED_FULL_PERMS),
        ("HR_ADMIN", EXPECTED_FULL_PERMS),
        ("it_admin", EXPECTED_FULL_PERMS),
        ("it-admin", EXPECTED_FULL_PERMS),
        ("executive", EXPECTED_FULL_PERMS),
        ("manager", EXPECTED_FULL_PERMS),
        ("employee", EXPECTED_READ_ONLY_PERMS),
    ],
)
async def test_get_announcements_permissions_per_role(role: str, expected_perms: list[str]) -> None:
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    app = _build_test_app(role, company_id, user_id)
    headers = _auth_headers(user_id, role, company_id)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res = await client.get("/api/v1/announcements/permissions", headers=headers)
        assert res.status_code == 200
        body = res.json()
        assert body["success"] is True
        assert body["data"]["permissions"] == expected_perms


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["hr_admin", "HR_ADMIN", "it_admin", "it-admin", "executive", "manager"])
async def test_management_roles_can_crud_publish_archive_delete(role: str) -> None:
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    app = _build_test_app(role, company_id, user_id)
    headers = _auth_headers(user_id, role, company_id)
    ann_id = uuid.uuid4()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_res = await client.post(
            "/api/v1/announcements",
            headers=headers,
            json={
                "title": "Quarterly Townhall",
                "description": "<p>All hands meeting</p>",
                "visibility": "ALL_EMPLOYEES",
                "status": "DRAFT",
            },
        )
        assert create_res.status_code == 201, create_res.text

        update_res = await client.patch(
            f"/api/v1/announcements/{ann_id}",
            headers=headers,
            json={"title": "Updated Townhall"},
        )
        assert update_res.status_code == 200, update_res.text

        publish_res = await client.post(
            f"/api/v1/announcements/{ann_id}/publish",
            headers=headers,
        )
        assert publish_res.status_code == 200, publish_res.text

        archive_res = await client.post(
            f"/api/v1/announcements/{ann_id}/archive",
            headers=headers,
        )
        assert archive_res.status_code == 200, archive_res.text

        delete_res = await client.delete(
            f"/api/v1/announcements/{ann_id}",
            headers=headers,
        )
        assert delete_res.status_code == 200, delete_res.text


@pytest.mark.asyncio
async def test_employee_gets_403_on_create_update_publish_archive_delete() -> None:
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    app = _build_test_app("employee", company_id, user_id)
    headers = _auth_headers(user_id, "employee", company_id)
    ann_id = uuid.uuid4()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (
            await client.post(
                "/api/v1/announcements",
                headers=headers,
                json={"title": "Blocked", "description": "Nope"},
            )
        ).status_code == 403
        assert (
            await client.patch(
                f"/api/v1/announcements/{ann_id}",
                headers=headers,
                json={"title": "Blocked"},
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/api/v1/announcements/{ann_id}/publish",
                headers=headers,
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/api/v1/announcements/{ann_id}/archive",
                headers=headers,
            )
        ).status_code == 403
        assert (
            await client.delete(
                f"/api/v1/announcements/{ann_id}",
                headers=headers,
            )
        ).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["super_admin", "super-admin", "SUPER_ADMIN"])
async def test_super_admin_remains_blocked_on_tenant_announcements(role: str) -> None:
    user_id = uuid.uuid4()
    app = _build_test_app(role, None, user_id)
    headers = _auth_headers(user_id, role, None, extra_claims={"is_super_admin": True})
    ann_id = uuid.uuid4()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/v1/announcements/permissions", headers=headers)).status_code == 403
        assert (
            await client.post(
                "/api/v1/announcements",
                headers=headers,
                json={"title": "Blocked", "description": "Nope"},
            )
        ).status_code == 403
        assert (await client.delete(f"/api/v1/announcements/{ann_id}", headers=headers)).status_code == 403
