"""Regression tests for announcement_rbac when admin users have an Employee row."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.core import announcement_rbac


class _FakeScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def scalars(self):
        return self

    def all(self):
        return self._value if isinstance(self._value, list) else []


class _FakeDB:
    def __init__(self, employee=None, manager=None):
        self._employee = employee
        self._manager = manager
        self._calls = 0

    async def execute(self, stmt):
        self._calls += 1
        sql = str(stmt)
        if "FROM employees" in sql:
            return _FakeScalarResult(self._employee)
        if "FROM managers" in sql:
            return _FakeScalarResult(self._manager)
        return _FakeScalarResult([])


@pytest.mark.asyncio
async def test_org_admin_with_default_employee_role_retains_create_permission() -> None:
    """An org_owner or hr_admin with an Employee row (role='employee') must keep announcements.create."""
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    emp = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=user_id,
        company_id=company_id,
        role="employee",
        role_metadata=None,
    )
    for role in ("org_owner", "hr_admin", "company_admin"):
        db = _FakeDB(employee=emp)
        actor = await announcement_rbac.get_announcement_actor(
            claims={"sub": str(user_id), "company_id": str(company_id), "role": role},
            db=db,  # type: ignore[arg-type]
        )
        assert actor.is_org_admin is True
        assert actor.has_permission("announcements.create") is True


@pytest.mark.asyncio
async def test_custom_enterprise_employee_role_still_overrides_base_role() -> None:
    """An hr_admin with Employee.role='hr_business_partner' must still be restricted."""
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    emp = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=user_id,
        company_id=company_id,
        role="hr_business_partner",
        role_metadata=None,
    )
    db = _FakeDB(employee=emp)
    actor = await announcement_rbac.get_announcement_actor(
        claims={"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"},
        db=db,  # type: ignore[arg-type]
    )
    assert actor.is_org_admin is False
    assert actor.has_permission("announcements.create") is False
    assert actor.has_permission("announcements.read") is True


@pytest.mark.asyncio
async def test_management_roles_and_aliases_receive_full_announcement_permissions() -> None:
    """hr_admin, it_admin, executive, manager and normalized aliases must receive all 12 permissions."""
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    emp = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=user_id,
        company_id=company_id,
        role="employee",
        role_metadata=None,
    )
    for role in ("hr_admin", "HR_ADMIN", "it_admin", "it-admin", "executive", "Executive", "manager", "dept-manager"):
        db = _FakeDB(employee=emp)
        actor = await announcement_rbac.get_announcement_actor(
            claims={"sub": str(user_id), "company_id": str(company_id), "role": role},
            db=db,  # type: ignore[arg-type]
        )
        assert actor.permissions == announcement_rbac.ANNOUNCEMENT_PERMISSION_SET
        assert actor.team_scoped is False


@pytest.mark.asyncio
async def test_regular_employee_still_denied_create_permission() -> None:
    """A regular employee must not receive announcements.create."""
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    emp = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=user_id,
        company_id=company_id,
        role="employee",
        role_metadata=None,
    )
    db = _FakeDB(employee=emp)
    actor = await announcement_rbac.get_announcement_actor(
        claims={"sub": str(user_id), "company_id": str(company_id), "role": "employee"},
        db=db,  # type: ignore[arg-type]
    )
    assert actor.is_org_admin is False
    assert actor.has_permission("announcements.create") is False
    assert actor.has_permission("announcements.read") is True


@pytest.mark.asyncio
async def test_management_roles_and_aliases_receive_full_announcement_permissions() -> None:
    """hr_admin, it_admin, executive, manager and normalized aliases must receive all 12 permissions."""
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    emp = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=user_id,
        company_id=company_id,
        role="employee",
        role_metadata=None,
    )
    for role in ("hr_admin", "HR_ADMIN", "it_admin", "it-admin", "executive", "Executive", "manager", "dept-manager"):
        db = _FakeDB(employee=emp)
        actor = await announcement_rbac.get_announcement_actor(
            claims={"sub": str(user_id), "company_id": str(company_id), "role": role},
            db=db,  # type: ignore[arg-type]
        )
        assert actor.permissions == announcement_rbac.ANNOUNCEMENT_PERMISSION_SET
        assert actor.team_scoped is False
