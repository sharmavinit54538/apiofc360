"""Integration & RBAC tests for Smart Activity Feed Service."""

from __future__ import annotations

from datetime import datetime, timezone
import re
import time
import uuid

import pytest
from sqlalchemy import text

from app.db.session import AsyncSessionLocal
from app.models.audit_log import AuditLog
from app.services.activity_feed_service import (
    ActivityFeedService,
    can_role_view_activity,
    record_activity,
)

UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)


@pytest.mark.asyncio
async def test_activity_normalization_removes_uuids_and_formats_fields():
    async with AsyncSessionLocal() as session:
        res = await session.execute(
            text(
                "SELECT id, company_id FROM employees WHERE company_id IS NOT NULL LIMIT 1"
            )
        )
        row = res.first()
        if not row:
            pytest.skip("No employee row in database for normalization check")
        emp_id, comp_id = row[0], row[1]

        log = AuditLog(
            id=uuid.uuid4(),
            company_id=comp_id,
            action="Employee Updated",
            details=f"Updated employee {emp_id}. Changed fields: company_email, geofence_radius_meters",
            created_at=datetime.now(timezone.utc),
        )
        svc = ActivityFeedService(session)
        items = await svc.normalize_logs([log], company_id=comp_id)
        assert len(items) == 1
        item = items[0]
        assert item.title == "Employee profile updated"
        assert "work email" in item.description
        assert "attendance location settings" in item.description
        assert not UUID_RE.search(item.description)


@pytest.mark.asyncio
async def test_deleted_employee_uses_safe_fallback_without_uuid():
    async with AsyncSessionLocal() as session:
        comp_res = await session.execute(text("SELECT id FROM companies LIMIT 1"))
        comp_id = comp_res.scalar_one_or_none()
        if not comp_id:
            pytest.skip("No company row in database")
        missing_emp = uuid.uuid4()
        log = AuditLog(
            id=uuid.uuid4(),
            company_id=comp_id,
            action="Employee Updated",
            details=f"Updated employee {missing_emp}. Changed fields: department_id",
            created_at=datetime.now(timezone.utc),
        )
        svc = ActivityFeedService(session)
        items = await svc.normalize_logs([log], company_id=comp_id)
        assert len(items) == 1
        assert "Former employee" in items[0].description
        assert str(missing_emp) not in items[0].description


@pytest.mark.asyncio
async def test_five_role_rbac_and_tenant_isolation():
    async with AsyncSessionLocal() as session:
        comp_res = await session.execute(text("SELECT id FROM companies LIMIT 1"))
        comp_id = comp_res.scalar_one_or_none()
        if not comp_id:
            pytest.skip("No company row in database")

        svc = ActivityFeedService(session)
        uid = uuid.uuid4()

        # Super admin should receive empty tenant feed
        sa_feed = await svc.get_feed(
            company_id=comp_id,
            caller_user_id=uid,
            caller_role="super_admin",
        )
        assert sa_feed.items == []

        # HR admin feed should never contain SUPER_ADMIN_ actions or raw UUIDs
        hr_feed = await svc.get_feed(
            company_id=comp_id,
            caller_user_id=uid,
            caller_role="hr_admin",
            limit=20,
        )
        for item in hr_feed.items:
            assert not item.event_type.startswith("SUPER_ADMIN_")
            assert not UUID_RE.search(item.description)

        # Cross-tenant isolation: random company_id must return 0 items
        other_feed = await svc.get_feed(
            company_id=uuid.uuid4(),
            caller_user_id=uid,
            caller_role="hr_admin",
        )
        assert other_feed.items == []
        assert other_feed.meta.total == 0


@pytest.mark.asyncio
async def test_realtime_rbac_filter_consistency():
    async with AsyncSessionLocal() as session:
        comp_id = uuid.uuid4()
        uid = uuid.uuid4()
        other_uid = uuid.uuid4()
        payroll_log = AuditLog(
            id=uuid.uuid4(),
            company_id=comp_id,
            user_id=other_uid,
            action="PAYROLL_FINALIZED",
            created_at=datetime.now(timezone.utc),
        )
        svc = ActivityFeedService(session)
        items = await svc.normalize_logs([payroll_log], company_id=comp_id, company_name="Test Co")
        item = items[0]

        assert can_role_view_activity(
            item, role="hr_admin", caller_user_id=uid, caller_emp_id=None, team_user_ids=set(), team_emp_ids=set()
        ) is True
        assert can_role_view_activity(
            item, role="executive", caller_user_id=uid, caller_emp_id=None, team_user_ids=set(), team_emp_ids=set()
        ) is True
        assert can_role_view_activity(
            item, role="employee", caller_user_id=uid, caller_emp_id=None, team_user_ids=set(), team_emp_ids=set()
        ) is False
        assert can_role_view_activity(
            item, role="manager", caller_user_id=uid, caller_emp_id=None, team_user_ids=set(), team_emp_ids=set()
        ) is False
        assert can_role_view_activity(
            item, role="it_admin", caller_user_id=uid, caller_emp_id=None, team_user_ids=set(), team_emp_ids=set()
        ) is False


@pytest.mark.asyncio
async def test_rolled_back_transaction_clears_pending_events():
    async with AsyncSessionLocal() as session:
        await record_activity(
            session,
            company_id=uuid.uuid4(),
            action="EMPLOYEE_CREATED",
            user_id=uuid.uuid4(),
            entity_type="employee",
            entity_id=str(uuid.uuid4()),
        )
        assert len(session.sync_session.info.get("_pending_activity_events", [])) == 1
        await session.rollback()
        assert session.sync_session.info.get("_pending_activity_events", []) == []


@pytest.mark.asyncio
async def test_activity_feed_query_latency():
    async with AsyncSessionLocal() as session:
        comp_res = await session.execute(text("SELECT id FROM companies LIMIT 1"))
        comp_id = comp_res.scalar_one_or_none()
        if not comp_id:
            pytest.skip("No company row in database")
        svc = ActivityFeedService(session)
        t0 = time.perf_counter()
        res = await svc.get_feed(
            company_id=comp_id,
            caller_user_id=uuid.uuid4(),
            caller_role="hr_admin",
            page=1,
            limit=20,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert elapsed_ms < 2000
        assert isinstance(res.meta.total, int)
