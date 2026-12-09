"""Comprehensive regression tests for Visitor Management remediation (VIS-01..VIS-12, VT-13)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1 import visitors as visitors_api
from app.models.visitor import Visitor


class _FakeResult:
    def __init__(self, *, scalar=None, scalars_list=None, one_row=None):
        self._scalar = scalar
        self._scalars_list = scalars_list or []
        self._one_row = one_row

    def scalar_one_or_none(self):
        return self._scalar

    def scalar_one(self):
        return self._scalar

    def scalars(self):
        return SimpleNamespace(all=lambda: self._scalars_list)

    def one(self):
        return self._one_row


def _make_claims(company_id: uuid.UUID, user_id: uuid.UUID, role: str = "org_owner") -> dict:
    return {
        "sub": str(user_id),
        "company_id": str(company_id),
        "role": role,
        "is_super_admin": False,
    }


def _make_user(company_id: uuid.UUID, user_id: uuid.UUID, role: str = "org_owner") -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        company_id=company_id,
        role=role,
        is_active=True,
        is_deleted=False,
    )


def _make_visitor(company_id: uuid.UUID, host_id: uuid.UUID, status: str = "scheduled") -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=uuid.uuid4(),
        company_id=company_id,
        name="Aarav Mehta",
        contact="+91 9876543210",
        purpose="Client meeting",
        host_employee_id=host_id,
        scheduled_at=now,
        organization="Acme Corp",
        vehicle_number="KA01AB1234",
        id_proof_type="Aadhaar",
        id_proof_number="1234-5678-9012",
        status=status,
        checked_in_at=None,
        checked_out_at=None,
        checked_in_by=None,
        checked_out_by=None,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.asyncio
async def test_vis01_update_rejects_explicit_null_required_fields():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    host_id = uuid.uuid4()
    visitor = _make_visitor(company_id, host_id)

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        _FakeResult(scalar=_make_user(company_id, user_id)),
        _FakeResult(scalar=None),  # employee lookup
        _FakeResult(scalar=visitor),
    ])

    for field in ("name", "contact", "purpose", "host_employee_id", "scheduled_at"):
        db.execute = AsyncMock(side_effect=[
            _FakeResult(scalar=_make_user(company_id, user_id)),
            _FakeResult(scalar=None),
            _FakeResult(scalar=visitor),
        ])
        payload = visitors_api.VisitorUpdate.model_validate({field: None})
        with pytest.raises(HTTPException) as exc:
            await visitors_api.update_visitor(
                visitor_id=visitor.id,
                payload=payload,
                claims=_make_claims(company_id, user_id),
                db=db,
            )
        assert exc.value.status_code == 422


def test_vis02_visitor_response_excludes_id_proof_fields():
    company_id = uuid.uuid4()
    host_id = uuid.uuid4()
    visitor = _make_visitor(company_id, host_id)
    resp = visitors_api._to_visitor_response(visitor, "Host Name")
    dumped = resp.model_dump()
    assert "id_proof_number" not in dumped
    assert "id_proof_type" not in dumped


@pytest.mark.asyncio
async def test_vis08_legacy_hr_settings_cannot_bypass_rbac():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        _FakeResult(scalar=_make_user(company_id, user_id, role="hr_admin")),
        _FakeResult(scalar=None),  # employee
        _FakeResult(scalar=None),  # SecurityPermission -> not granted
    ])
    with pytest.raises(HTTPException) as exc:
        await visitors_api._visitor_access(_make_claims(company_id, user_id, role="hr_admin"), db, "read")
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_vis09_and_vis10_checkout_records_actor_and_audit():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    host_id = uuid.uuid4()
    visitor = _make_visitor(company_id, host_id, status="checked_in")
    visitor.checked_in_at = datetime.now(timezone.utc)
    visitor.checked_in_by = user_id

    host = SimpleNamespace(id=host_id, company_id=company_id, first_name="Priya", last_name="Nair")
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(side_effect=[
        _FakeResult(scalar=_make_user(company_id, user_id)),
        _FakeResult(scalar=None),  # employee
        _FakeResult(scalar=visitor),
        _FakeResult(scalar=host),
    ])

    res = await visitors_api.check_out_visitor(
        visitor_id=visitor.id,
        claims=_make_claims(company_id, user_id),
        db=db,
    )
    assert res.data.checked_out_by == user_id
    assert res.data.status == "checked_out"
    assert db.add.call_count == 1
    audit_entry = db.add.call_args[0][0]
    assert audit_entry.action == "VISITOR_CHECKED_OUT"
    assert audit_entry.actor_id == str(user_id)


def test_vis11_phone_validation_rejects_malformed_and_accepts_valid():
    for bad in ("---", "   ", "()()", "abc1234", "123"):
        with pytest.raises(ValidationError):
            visitors_api.VisitorCreate(
                name="Test",
                contact=bad,
                purpose="Meeting",
                host_employee_id=uuid.uuid4(),
                scheduled_at=datetime.now(timezone.utc),
            )
    for good in ("+91 98765 43210", "9876543210", "+1 (415) 555-2671"):
        model = visitors_api.VisitorCreate(
            name="Test",
            contact=good,
            purpose="Meeting",
            host_employee_id=uuid.uuid4(),
            scheduled_at=datetime.now(timezone.utc),
        )
        assert model.contact == good.strip()


@pytest.mark.asyncio
async def test_vis12_date_to_max_does_not_overflow():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        _FakeResult(scalar=_make_user(company_id, user_id)),
        _FakeResult(scalar=None),  # employee
        _FakeResult(scalar="UTC"),  # company timezone
        _FakeResult(scalar=0),  # total count
        _FakeResult(scalars_list=[]),  # visitors list
    ])
    res = await visitors_api.list_visitors(
        page=1,
        limit=20,
        status_filter=None,
        host_employee_id=None,
        date_from=date(2026, 1, 1),
        date_to=date(9999, 12, 31),
        search=None,
        claims=_make_claims(company_id, user_id),
        db=db,
    )
    assert res.success is True
    assert res.data.total == 0


def test_vt13_visitor_status_server_default():
    status_col = Visitor.__table__.c.status
    assert status_col.server_default is not None
    assert str(status_col.server_default.arg) == "scheduled"
