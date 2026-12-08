"""Focused visitor API security and request contract regression tests."""

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1.visitors import VisitorCreate, VisitorUpdate, _get_company_id, _visitor_access


class Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class Database:
    def __init__(self, *values):
        self.values = iter(values)

    async def execute(self, statement):
        return Result(next(self.values))


def actor(role="receptionist"):
    return SimpleNamespace(role=role)


def claims(role="receptionist"):
    return {"role": role, "company_id": str(uuid.uuid4()), "sub": str(uuid.uuid4())}


def test_platform_admin_cannot_access_visitor_records():
    claims = {"role": "super_admin", "is_super_admin": True, "company_id": str(uuid.uuid4())}
    with pytest.raises(HTTPException) as error:
        asyncio.run(_visitor_access(claims, None, "read"))
    assert error.value.status_code == 403


def test_unknown_role_cannot_read_visitor_records():
    with pytest.raises(HTTPException) as error:
        asyncio.run(_visitor_access(claims("unknown"), Database(actor("unknown"), None, None, None), "read"))
    assert error.value.status_code == 403


def test_database_permission_is_action_specific():
    principal = claims()
    assert asyncio.run(_visitor_access(principal, Database(actor(), None, uuid.uuid4()), "check_in")) is None
    with pytest.raises(HTTPException) as error:
        asyncio.run(_visitor_access(principal, Database(actor(), None, None, None), "check_out"))
    assert error.value.status_code == 403


def test_inactive_or_cross_tenant_membership_denied():
    with pytest.raises(HTTPException) as error:
        asyncio.run(_visitor_access(claims(), Database(None), "read"))
    assert error.value.status_code == 403


def test_stale_owner_claim_does_not_grant_tenant_wide_access():
    principal = claims("org_owner")
    with pytest.raises(HTTPException) as error:
        asyncio.run(_visitor_access(principal, Database(actor("employee"), None, None, None), "check_in"))
    assert error.value.status_code == 403


def test_current_owner_role_has_tenant_scope():
    principal = claims("employee")
    assert asyncio.run(_visitor_access(principal, Database(actor("org_owner"), None), "read")) is None


def test_invalid_tenant_claim_is_forbidden():
    with pytest.raises(HTTPException) as error:
        asyncio.run(_get_company_id({"company_id": "invalid"}))
    assert error.value.status_code == 403


def test_visitor_registration_rejects_extra_fields_and_bad_phone():
    payload = {
        "name": "Test Visitor", "contact": "+1 555 0101", "purpose": "Meeting",
        "host_employee_id": uuid.uuid4(), "scheduled_at": datetime.now(timezone.utc),
    }
    with pytest.raises(ValidationError):
        VisitorCreate.model_validate({**payload, "status": "checked_in"})
    with pytest.raises(ValidationError):
        VisitorCreate.model_validate({**payload, "contact": "<script>"})
    with pytest.raises(ValidationError):
        VisitorUpdate.model_validate({"company_id": uuid.uuid4()})
