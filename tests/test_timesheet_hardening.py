"""Focused regressions for timesheet authorization and input boundaries."""

from decimal import Decimal
import uuid
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.timesheets import _authorize_timesheet_actor
from app.core.exceptions import AppException, BadRequestException, ForbiddenException
from app.models.company import Company
from app.models.employee import Employee
from app.repositories.timesheet_repository import TimesheetRepository
from app.schemas.timesheet import TimesheetEntryCreate
from app.services.timesheet_service import TimesheetService
from app.api.v1.hr_ops_analytics import get_ai_timesheet_suggestions


@pytest.mark.parametrize("role,review,allowed", [
    ("super_admin", False, False),
    ("super_admin", True, False),
    ("employee", True, False),
    ("employee", False, True),
    ("manager", True, True),
    ("hr_admin", True, True),
])
def test_actor_roles_and_identity(role, review, allowed):
    company_id, user_id = uuid.uuid4(), uuid.uuid4()
    employee = Employee(id=uuid.uuid4(), user_id=user_id, company_id=company_id)
    company = Company(id=company_id)
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": role}
    if allowed:
        assert _authorize_timesheet_actor(claims, employee, company, review=review)
    else:
        with pytest.raises(AppException) as exc:
            _authorize_timesheet_actor(claims, employee, company, review=review)
        assert exc.value.status_code == 403

    claims["sub"] = str(uuid.uuid4())
    with pytest.raises(AppException):
        _authorize_timesheet_actor(claims, employee, company, review=review)


def test_combined_hours_and_duplicate_projects():
    entry = lambda project, hours: TimesheetEntryCreate(project_id=project, monday_hours=hours)
    with pytest.raises(BadRequestException):
        TimesheetService._validate_entries([entry("a", Decimal("13")), entry("b", Decimal("12"))])
    with pytest.raises(BadRequestException):
        TimesheetService._validate_entries([entry("a", Decimal("1")), entry("a", Decimal("2"))])
    TimesheetService._validate_entries([entry("a", Decimal("8"))])


@pytest.mark.asyncio
async def test_review_requires_authorized_scope_before_query():
    session = AsyncMock()
    service = TimesheetService(session)
    with pytest.raises(ForbiddenException):
        await service.review_timesheet(uuid.uuid4(), "APPROVED", uuid.uuid4(),
                                       company_id=uuid.uuid4(), reviewer_employee_id=uuid.uuid4(),
                                       reviewer_role="super_admin")
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_review_query_locks_tenant_scoped_row():
    session = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    session.execute.return_value = result
    await TimesheetRepository(session).get_timesheet_by_id(uuid.uuid4(), uuid.uuid4(), for_update=True)
    stmt = session.execute.await_args.args[0]
    assert stmt._for_update_arg is not None
    assert "company_id" in str(stmt)


@pytest.mark.asyncio
async def test_ai_suggestions_use_only_existing_entries():
    company_id, user_id, employee_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    employee = Employee(id=employee_id, user_id=user_id, company_id=company_id)
    session = AsyncMock()
    employee_result = MagicMock()
    employee_result.scalar_one_or_none.return_value = employee
    entry_result = MagicMock()
    entry_result.all.return_value = []
    session.execute.side_effect = [employee_result, employee_result, entry_result]
    result = await get_ai_timesheet_suggestions(
        employee_id=None, date_from=date(2026, 12, 1), date_to=date(2026, 12, 4),
        claims={"sub": str(user_id), "company_id": str(company_id), "role": "employee"},
        db=session,
    )
    assert result.data["suggestions"] == []
