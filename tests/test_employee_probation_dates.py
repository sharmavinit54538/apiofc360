"""Regression tests for employee probation calendar arithmetic and creation."""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest
from pydantic import ValidationError

from app.schemas.employee.create import EmployeeCreate
from app.schemas.employee.profile import EmployeeResponse
from app.schemas.employee_onboarding import EmploymentDetailsInput
from app.services.employee_onboarding_service import EmployeeOnboardingService
from app.services.employee_service import EmployeeService
from app.utils.calendar_dates import add_calendar_months


CASES = [
    (date(2026, 11, 30), 3, date(2027, 2, 28)),
    (date(2027, 11, 30), 3, date(2028, 2, 29)),
    (date(2027, 1, 31), 1, date(2027, 2, 28)),
    (date(2027, 3, 31), 1, date(2027, 4, 30)),
    (date(2026, 12, 31), 1, date(2027, 1, 31)),
    (date(2026, 11, 15), 3, date(2027, 2, 15)),
]


def payload(joining_date: date, months: int | None) -> EmployeeCreate:
    return EmployeeCreate(
        employee_id="EMP-PROBATION-TEST",
        first_name="Test", last_name="Employee",
        personal_email="probation@example.com", phone="9876543210",
        department="HR", designation="Analyst",
        joining_date=joining_date, probation_period_months=months,
    )


@pytest.mark.parametrize("joining_date,months,expected", CASES)
def test_calendar_month_clamping(joining_date, months, expected):
    assert add_calendar_months(joining_date, months) == expected


@pytest.mark.parametrize("joining_date,months,expected", CASES)
@pytest.mark.asyncio
async def test_employee_creation_stores_correct_probation_date(joining_date, months, expected):
    session = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    session.execute.return_value = result
    repo = AsyncMock()
    repo.get_by_personal_email.return_value = None
    repo.get_any_by_personal_email.return_value = None
    repo.get_by_employee_id.return_value = None
    employee = MagicMock(id=uuid.uuid4())
    repo.create_employee.return_value = employee
    repo.get_by_id.return_value = employee
    response = MagicMock()
    service = EmployeeService(session=session, employee_repository=repo, auth_repository=AsyncMock(), email_service=AsyncMock())
    with patch("app.services.employee_service.EmployeeResponse.model_validate", return_value=response):
        await service.create_employee(uuid.uuid4(), uuid.uuid4(), payload(joining_date, months))
    kwargs = repo.create_employee.call_args.kwargs
    assert kwargs["joining_date"] == joining_date
    assert kwargs["probation_end_date"] == expected
    assert kwargs["probation_period_months"] == months
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_company_days_policy_used_when_months_omitted():
    session = AsyncMock()
    company_result = MagicMock()
    company_result.scalar_one_or_none.return_value = None
    policy_result = MagicMock()
    policy_result.scalar_one_or_none.return_value = 45
    session.execute.side_effect = [company_result, policy_result]
    repo = AsyncMock()
    repo.get_by_personal_email.return_value = None
    repo.get_any_by_personal_email.return_value = None
    repo.get_by_employee_id.return_value = None
    employee = MagicMock(id=uuid.uuid4())
    repo.create_employee.return_value = employee
    repo.get_by_id.return_value = employee
    service = EmployeeService(session=session, employee_repository=repo, auth_repository=AsyncMock(), email_service=AsyncMock())
    with patch("app.services.employee_service.EmployeeResponse.model_validate", return_value=MagicMock()):
        await service.create_employee(uuid.uuid4(), uuid.uuid4(), payload(date(2026, 11, 30), None))
    assert repo.create_employee.call_args.kwargs["probation_end_date"] == date(2026, 11, 30) + timedelta(days=45)


@pytest.mark.asyncio
async def test_related_record_failure_rolls_back_employee_insert():
    session = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    session.execute.return_value = result
    repo = AsyncMock()
    repo.get_by_personal_email.return_value = None
    repo.get_any_by_personal_email.return_value = None
    repo.get_by_employee_id.return_value = None
    repo.create_employee.return_value = MagicMock(id=uuid.uuid4())
    repo.create_onboarding_steps.side_effect = RuntimeError("related insert failed")
    service = EmployeeService(session=session, employee_repository=repo, auth_repository=AsyncMock(), email_service=AsyncMock())
    with pytest.raises(RuntimeError, match="related insert failed"):
        await service.create_employee(uuid.uuid4(), uuid.uuid4(), payload(date(2026, 11, 30), 3))
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_response_validation_failure_rolls_back_before_commit():
    session = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    session.execute.return_value = result
    repo = AsyncMock()
    repo.get_by_personal_email.return_value = None
    repo.get_any_by_personal_email.return_value = None
    repo.get_by_employee_id.return_value = None
    repo.create_employee.return_value = MagicMock(id=uuid.uuid4())
    repo.get_by_id.return_value = repo.create_employee.return_value
    service = EmployeeService(session=session, employee_repository=repo, auth_repository=AsyncMock(), email_service=AsyncMock())
    with patch("app.services.employee_service.EmployeeResponse.model_validate", side_effect=ValueError("invalid response")):
        with pytest.raises(ValueError, match="invalid response"):
            await service.create_employee(uuid.uuid4(), uuid.uuid4(), payload(date(2026, 11, 30), 3))
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("months", [-1, 37])
def test_invalid_probation_duration_is_validation_error(months):
    with pytest.raises(ValidationError):
        payload(date(2026, 11, 30), months)


@pytest.mark.asyncio
async def test_onboarding_probation_change_recalculates_end_date():
    db = AsyncMock()
    db.add = MagicMock()
    service = EmployeeOnboardingService(db)
    service._mark_step_completed = AsyncMock()
    employee = MagicMock(
        id=uuid.uuid4(), joining_date=date(2027, 11, 30),
        employee_onboarding_step=3,
    )
    await service.save_employment_details(employee, {"probation_period_months": 3})
    assert employee.probation_end_date == date(2028, 2, 29)
    await service.save_employment_details(employee, {"probation_period_months": 0})
    assert employee.probation_end_date is None


def test_onboarding_rejects_invalid_probation_duration():
    fields = dict(employee_id="EMP1", department="HR", designation="Analyst",
                  employment_type="FULL_TIME", joining_date=date(2026, 11, 30))
    with pytest.raises(ValidationError):
        EmploymentDetailsInput(**fields, probation_period_months=37)


@pytest.mark.asyncio
async def test_employee_api_rejects_invalid_probation_duration():
    from httpx import ASGITransport, AsyncClient
    from fastapi import FastAPI
    from app.api.employees import get_employee_service, require_tenant_hr_admin, router

    claims = {"sub": str(uuid.uuid4()), "company_id": str(uuid.uuid4()), "role": "hr_admin"}
    service = AsyncMock()
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[require_tenant_hr_admin] = lambda: claims
    app.dependency_overrides[get_employee_service] = lambda: service
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/v1/employees",
                json={
                    "first_name": "Test", "last_name": "Employee",
                    "personal_email": "probation@example.com", "phone": "9876543210",
                    "department": "HR", "designation": "Analyst",
                    "joining_date": "2026-11-30", "probation_period_months": 37,
                },
            )
        assert response.status_code == 422
        service.create_employee.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(require_tenant_hr_admin, None)
        app.dependency_overrides.pop(get_employee_service, None)


@pytest.mark.asyncio
async def test_hr_admin_employee_api_returns_created_with_probation_date():
    from httpx import ASGITransport, AsyncClient
    from fastapi import FastAPI
    from app.api.employees import get_employee_service, require_tenant_hr_admin, router

    company_id = uuid.uuid4()
    claims = {"sub": str(uuid.uuid4()), "company_id": str(company_id), "role": "hr_admin"}
    data = {name: None for name in EmployeeResponse.model_fields}
    data.update(
        id=uuid.uuid4(), employee_id="EMP-PROBATION-TEST",
        first_name="Test", last_name="Employee", personal_email="probation@example.com",
        phone="9876543210", department="HR", designation="Analyst",
        employment_type="FULL_TIME", employment_status="PROBATION",
        joining_date=date(2026, 11, 30), probation_end_date=date(2027, 2, 28),
        role="employee", status="INVITED", is_deleted=False,
        created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
        email_sent=True,
    )
    service = AsyncMock()
    service.create_employee.return_value = EmployeeResponse.model_construct(**data)
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[require_tenant_hr_admin] = lambda: claims
    app.dependency_overrides[get_employee_service] = lambda: service
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/employees",
            json={
                "first_name": "Test", "last_name": "Employee",
                "personal_email": "probation@example.com", "phone": "9876543210",
                "department": "HR", "designation": "Analyst",
                "joining_date": "2026-11-30", "probation_period_months": 3,
            },
        )
    assert response.status_code == 201
    assert response.json()["data"]["probation_end_date"] == "2027-02-28"
    assert service.create_employee.await_args.args[1] == company_id


