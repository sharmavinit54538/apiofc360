"""Tests for Leave Apply & Approve transaction atomicity, post-commit serialization, and side-effect resilience."""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.exceptions import ConflictException
from app.schemas.leave import LeaveRequestCreate, LeaveRequestDetailResponse
from app.services.leave_service import LeaveService


def _make_employee(company_id: uuid.UUID, user_id: uuid.UUID, manager_id: uuid.UUID | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        company_id=company_id,
        user_id=user_id,
        employee_id="EMP-001",
        first_name="Alice",
        last_name="Smith",
        department="Engineering",
        department_rel=SimpleNamespace(department_name="Engineering"),
        reporting_manager_id=manager_id,
        manager_id=manager_id,
        is_deleted=False,
    )


def _make_leave_request(emp: SimpleNamespace, status: str = "PENDING", reviewed_by: SimpleNamespace | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        employee_id=emp.id,
        employee=emp,
        employee_name=f"{emp.first_name} {emp.last_name}",
        employee_code=emp.employee_id,
        department="Engineering",
        leave_type="Sick Leave",
        start_date=date(2026, 12, 15),
        end_date=date(2026, 12, 16),
        total_days=Decimal("2.0"),
        reason="Medical appointment",
        status=status,
        approved_by_id=reviewed_by.id if reviewed_by and status == "APPROVED" else None,
        reviewed_by_id=reviewed_by.id if reviewed_by else None,
        reviewed_by=reviewed_by,
        reviewed_by_name=f"{reviewed_by.first_name} {reviewed_by.last_name}" if reviewed_by else None,
        reviewed_at=datetime.now(timezone.utc) if reviewed_by else None,
        rejection_reason=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        duration_type="FULL_DAY",
        half_day_dates=None,
    )


@pytest.mark.asyncio
async def test_apply_leave_succeeds_when_notification_fails_and_reloads_for_serialization():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    mgr_id = uuid.uuid4()
    emp = _make_employee(company_id=company_id, user_id=user_id, manager_id=mgr_id)
    mgr = _make_employee(company_id=company_id, user_id=uuid.uuid4())
    mgr.id = mgr_id

    leave_obj = _make_leave_request(emp, status="PENDING")
    policy = SimpleNamespace(total_days=Decimal("10.0"), used_days=Decimal("0.0"))

    session = AsyncMock()
    session.get = AsyncMock(side_effect=lambda model, pk: emp if pk == emp.id else (mgr if pk == mgr_id else None))
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.refresh = AsyncMock()

    service = LeaveService(session)
    service.validate_payroll_periods_not_locked = AsyncMock()
    service._validate_employee_eligibility = AsyncMock()
    service.repo = MagicMock()
    service.repo.check_leave_overlap = AsyncMock(return_value=False)
    service.repo.get_employee_leave_policy_by_type_for_date = AsyncMock(return_value=policy)
    service.repo.get_pending_leave_days_by_type = AsyncMock(return_value=Decimal("0.0"))
    service.repo.create_leave_request = AsyncMock(return_value=leave_obj)
    service.repo.get_leave_by_id = AsyncMock(return_value=leave_obj)

    payload = LeaveRequestCreate(
        leave_type="Sick Leave",
        start_date=date(2026, 12, 15),
        end_date=date(2026, 12, 16),
        reason="Medical appointment",
    )

    with (
        patch("app.services.leave_service.calculate_leave_duration", AsyncMock(return_value=Decimal("2.0"))),
        patch("app.services.payroll.legacy_balance_guard.assert_leave_unowned", AsyncMock()),
        patch("app.services.notification_service.notify", AsyncMock(side_effect=RuntimeError("SMTP down"))),
    ):
        result = await service.apply_leave(emp.id, payload, role="employee")

    # Core commit happened before notification; notification failure rolled back only post-commit session
    assert session.commit.await_count >= 1
    assert session.rollback.await_count == 1
    service.repo.get_leave_by_id.assert_awaited_once_with(leave_obj.id)
    serialized = LeaveRequestDetailResponse.model_validate(result)
    assert serialized.id == leave_obj.id
    assert serialized.employee_name == "Alice Smith"
    assert serialized.status == "PENDING"


@pytest.mark.asyncio
async def test_apply_leave_duplicate_overlap_returns_conflict():
    company_id = uuid.uuid4()
    emp = _make_employee(company_id=company_id, user_id=uuid.uuid4())

    session = AsyncMock()
    session.get = AsyncMock(return_value=emp)

    service = LeaveService(session)
    service.validate_payroll_periods_not_locked = AsyncMock()
    service.repo = MagicMock()
    service.repo.check_leave_overlap = AsyncMock(return_value=True)

    payload = LeaveRequestCreate(
        leave_type="Sick Leave",
        start_date=date(2026, 12, 15),
        end_date=date(2026, 12, 16),
        reason="Medical appointment",
    )

    with (
        patch("app.services.leave_service.calculate_leave_duration", AsyncMock(return_value=Decimal("2.0"))),
        patch("app.services.payroll.legacy_balance_guard.assert_leave_unowned", AsyncMock()),
    ):
        with pytest.raises(ConflictException) as exc_info:
            await service.apply_leave(emp.id, payload, role="employee")

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "LEAVE_DATE_OVERLAP"


@pytest.mark.asyncio
async def test_review_leave_approve_succeeds_when_notification_fails_and_reloads_for_serialization():
    company_id = uuid.uuid4()
    reviewer_user_id = uuid.uuid4()
    reviewer_user = SimpleNamespace(id=reviewer_user_id, first_name="Bob", last_name="Manager")
    emp = _make_employee(company_id=company_id, user_id=uuid.uuid4())

    pending_leave = _make_leave_request(emp, status="PENDING")
    approved_leave = _make_leave_request(emp, status="APPROVED", reviewed_by=reviewer_user)
    approved_leave.id = pending_leave.id

    policy = SimpleNamespace(total_days=Decimal("10.0"), used_days=Decimal("0.0"))

    session = AsyncMock()
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.refresh = AsyncMock()

    service = LeaveService(session)
    service.validate_payroll_periods_not_locked = AsyncMock()
    service._sync_attendance_for_approved_leave = AsyncMock()
    service._reconcile_roster_on_approved_leave = AsyncMock()
    service.repo = MagicMock()
    service.repo.get_leave_by_id = AsyncMock(side_effect=[pending_leave, approved_leave])
    service.repo.get_employee_leave_policy_by_type_for_date = AsyncMock(return_value=policy)
    service.repo.get_pending_leave_days_by_type = AsyncMock(return_value=Decimal("0.0"))

    with (
        patch("app.services.leave_service.assert_attendance_period_editable", AsyncMock(return_value=None)),
        patch("app.services.leave_service.attendance_period_block_reason", return_value=None),
        patch("app.services.payroll.legacy_balance_guard.assert_leave_unowned", AsyncMock()),
        patch("app.services.notification_service.notify", AsyncMock(side_effect=RuntimeError("Push service down"))),
    ):
        result = await service.review_leave(
            leave_id=pending_leave.id,
            status="APPROVED",
            reviewer_user_id=reviewer_user_id,
            reviewer_role="hr_admin",
            reviewer_company_id=company_id,
        )

    assert policy.used_days == Decimal("2.0")
    service._sync_attendance_for_approved_leave.assert_awaited_once()
    assert session.commit.await_count >= 1
    assert session.rollback.await_count == 1
    serialized = LeaveRequestDetailResponse.model_validate(result)
    assert serialized.status == "APPROVED"
    assert serialized.reviewed_by_name == "Bob Manager"


@pytest.mark.asyncio
async def test_review_leave_duplicate_approve_by_different_reviewer_returns_conflict():
    company_id = uuid.uuid4()
    first_reviewer = SimpleNamespace(id=uuid.uuid4(), first_name="Bob", last_name="Manager")
    second_reviewer_id = uuid.uuid4()
    emp = _make_employee(company_id=company_id, user_id=uuid.uuid4())
    already_approved = _make_leave_request(emp, status="APPROVED", reviewed_by=first_reviewer)

    session = AsyncMock()
    service = LeaveService(session)
    service.repo = MagicMock()
    service.repo.get_leave_by_id = AsyncMock(return_value=already_approved)

    with pytest.raises(ConflictException) as exc_info:
        await service.review_leave(
            leave_id=already_approved.id,
            status="APPROVED",
            reviewer_user_id=second_reviewer_id,
            reviewer_role="hr_admin",
            reviewer_company_id=company_id,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "LEAVE_ALREADY_REVIEWED"
