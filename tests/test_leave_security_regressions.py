"""Focused leave authorization and allocation regressions."""

import uuid
from datetime import date
from types import SimpleNamespace
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from app.core.exceptions import AppException, BadRequestException, ConflictException
from app.api.leaves import _get_current_employee_id, get_employee_balances
from app.api.settings import get_leave_settings as get_legacy_leave_settings
from app.routers.settings import get_leave_settings as get_core_leave_settings
from app.models.employee import Employee
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.repositories.leave_repository import LeaveRepository
from app.services.leave_policy_assignment_service import LeavePolicyAssignmentService
from app.services.leave_service import LeaveService


@pytest.mark.asyncio
async def test_balance_read_does_not_create_allocations():
    session = AsyncMock()
    service = LeaveService(session)
    policies = [EmployeeLeavePolicy(
        leave_type="Custom Leave", total_days=Decimal("4"), used_days=Decimal("1")
    )]
    policy_result = MagicMock()
    policy_result.scalars.return_value.all.return_value = policies
    active_result = MagicMock()
    active_result.scalars.return_value.all.return_value = policies
    pending_result = MagicMock()
    pending_result.scalar.return_value = Decimal("0")
    session.execute = AsyncMock(side_effect=[policy_result, active_result, pending_result])

    with patch.object(LeavePolicyAssignmentService, "resolve_applicable_policies", new_callable=AsyncMock, return_value=[]), \
         patch.object(LeaveRepository, "get_employee_leave_policies", new_callable=AsyncMock, return_value=policies), \
         patch.object(LeaveRepository, "get_pending_leave_days_by_type", new_callable=AsyncMock, return_value=Decimal("0")), \
         patch.object(service.balance_calculator, "_calculate_encashment_deductions", new_callable=AsyncMock, return_value=Decimal("0")), \
         patch.object(service.balance_calculator, "_calculate_expired_leaves", new_callable=AsyncMock, return_value=Decimal("0")):
        balances = await service.get_leave_balances(uuid.uuid4())

    assert [(balance.leave_type, balance.remaining_days) for balance in balances] == [
        ("Custom Leave", 3.0)
    ]
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_reservation_is_visible_without_double_counting_entitlement():
    session = AsyncMock()
    service = LeaveService(session)
    policy = EmployeeLeavePolicy(
        leave_type="Annual Leave", total_days=Decimal("12"), used_days=Decimal("0")
    )
    all_policies = MagicMock()
    all_policies.scalars.return_value.all.return_value = [policy]
    active_policy = MagicMock()
    active_policy.scalars.return_value.all.return_value = [policy]
    pending = MagicMock()
    pending.scalar.return_value = Decimal("3")
    session.execute = AsyncMock(side_effect=[all_policies, active_policy, pending])

    with patch.object(LeavePolicyAssignmentService, "resolve_applicable_policies", new_callable=AsyncMock, return_value=[]), \
         patch.object(LeaveRepository, "get_employee_leave_policies", new_callable=AsyncMock, return_value=[policy]), \
         patch.object(LeaveRepository, "get_pending_leave_days_by_type", new_callable=AsyncMock, return_value=Decimal("3")), \
         patch.object(service.balance_calculator, "_calculate_encashment_deductions", new_callable=AsyncMock, return_value=Decimal("0")), \
         patch.object(service.balance_calculator, "_calculate_expired_leaves", new_callable=AsyncMock, return_value=Decimal("0")):
        balances = await service.get_leave_balances(uuid.uuid4())

    assert len(balances) == 1
    assert balances[0].total_days == 12
    assert balances[0].pending_days == 3
    assert balances[0].remaining_days == 12
    assert balances[0].available_days == 9
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_super_admin_cannot_review_or_cancel_even_via_service():
    service = LeaveService(AsyncMock())
    service.repo.get_leave_by_id = AsyncMock()
    with pytest.raises(AppException) as review_error:
        await service.review_leave(
            uuid.uuid4(), "APPROVED", uuid.uuid4(), "super_admin", uuid.uuid4()
        )
    with pytest.raises(AppException) as cancel_error:
        await service.cancel_leave(
            uuid.uuid4(), uuid.uuid4(), "super_admin", uuid.uuid4()
        )
    assert review_error.value.status_code == cancel_error.value.status_code == 403
    service.repo.get_leave_by_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_manager_scope_is_applied_before_pagination_and_count():
    session = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    result.scalar.return_value = 0
    session.execute.return_value = result
    repo = LeaveRepository(session)
    company_id, manager_id = uuid.uuid4(), uuid.uuid4()
    result = await repo.get_all_leave_requests(
        company_id, manager_employee_id=manager_id, limit=10, offset=10
    )
    count = await repo.count_all_leave_requests(
        company_id, manager_employee_id=manager_id
    )

    assert result == []
    assert count == 0
    list_sql = str(
        session.execute.await_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    count_sql = str(
        session.execute.await_args_list[1].args[0].compile(dialect=postgresql.dialect())
    )
    for sql in (list_sql, count_sql):
        assert "reporting_manager_id" in sql
        assert "manager_id" in sql
        assert "company_id" in sql


@pytest.mark.asyncio
async def test_manager_cannot_read_non_report_balance():
    company_id, manager_id, employee_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    employee = Employee(id=employee_id, company_id=company_id)
    service = MagicMock()
    service.repo.get_employee_by_id = AsyncMock(return_value=employee)
    service.repo.get_employee_id_by_user_id = AsyncMock(return_value=manager_id)
    service.get_leave_balances = AsyncMock()

    with patch("app.api.leaves.LeaveService", return_value=service):
        with pytest.raises(AppException) as error:
            await get_employee_balances(
                employee_id,
                claims={
                    "role": "manager",
                    "company_id": str(company_id),
                    "sub": str(uuid.uuid4()),
                },
                db=AsyncMock(),
            )

    assert error.value.status_code == 403
    service.get_leave_balances.assert_not_awaited()


@pytest.mark.asyncio
async def test_own_balance_rejects_employee_from_different_company():
    company_id = uuid.uuid4()
    employee = Employee(id=uuid.uuid4(), company_id=uuid.uuid4())
    with patch.object(LeaveRepository, "get_employee_by_user_id", new=AsyncMock(return_value=employee)):
        with pytest.raises(AppException) as error:
            await _get_current_employee_id(
                {"role": "employee", "company_id": str(company_id), "sub": str(uuid.uuid4())},
                AsyncMock(),
            )
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_leave_approval_does_not_overwrite_real_attendance():
    session = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.first.return_value = SimpleNamespace(punch_verified_by="FACE")
    session.execute.return_value = result
    emp = SimpleNamespace(company_id=uuid.uuid4())
    leave = SimpleNamespace(
        employee=emp, employee_id=uuid.uuid4(), leave_type="Sick Leave",
        start_date=date(2026, 12, 10), end_date=date(2026, 12, 10),
        duration_type="FULL_DAY", half_day_dates=None,
    )
    with patch("app.services.leave_service.is_working_day", new_callable=AsyncMock, return_value=True):
        with pytest.raises(ConflictException, match="Attendance already exists"):
            await LeaveService(session)._sync_attendance_for_approved_leave(leave)
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint", [get_legacy_leave_settings, get_core_leave_settings]
)
async def test_super_admin_cannot_read_leave_settings(endpoint):
    with pytest.raises(HTTPException) as error:
        await endpoint(
            claims={"role": "super_admin", "company_id": str(uuid.uuid4())},
            session=AsyncMock(),
        )
    assert error.value.status_code == 403
