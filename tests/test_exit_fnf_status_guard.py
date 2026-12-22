"""Tests for PATCH /api/v1/exits/{id}/fnf status lock guard."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.exceptions import AppException
from app.core.exit_state_machine import ExitStatus
from app.schemas.exit import FnfCreate
from app.services.exit_service import ExitService


@pytest.mark.parametrize(
    "locked_status",
    ["UNDER_REVIEW", "APPROVED", "FINALIZED", "PAYMENT_INITIATED", "PAID", "SETTLED"],
)
@pytest.mark.asyncio
async def test_submit_fnf_rejects_locked_payroll_status_with_400(locked_status: str):
    company_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    exit_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    payroll_id = uuid.uuid4()

    session = AsyncMock()
    repo = MagicMock()
    auth_repo = MagicMock()
    employee_repo = MagicMock()

    exit_obj = SimpleNamespace(
        id=exit_id,
        company_id=company_id,
        employee_id=emp_id,
        is_deleted=False,
        status=ExitStatus.FNF_PENDING.value,
    )
    repo.get_exit_by_id = AsyncMock(return_value=exit_obj)
    repo.get_fnf_by_exit_id = AsyncMock(
        return_value=SimpleNamespace(id=uuid.uuid4(), exit_id=exit_id, payroll_settlement_id=payroll_id)
    )
    employee_repo.get_by_user_id = AsyncMock(return_value=None)
    employee_repo.get_by_id = AsyncMock(
        return_value=SimpleNamespace(id=emp_id, company_id=company_id, is_deleted=False)
    )

    service = ExitService(
        session=session,
        repo=repo,
        auth_repo=auth_repo,
        employee_repo=employee_repo,
    )
    payroll_fnf = SimpleNamespace(
        id=payroll_id,
        company_id=company_id,
        employee_id=emp_id,
        status=locked_status,
    )
    service._fetch_exit_payroll_settlements = AsyncMock(return_value=([payroll_fnf], []))

    with pytest.raises(AppException) as exc_info:
        await service.submit_fnf(
            exit_id,
            FnfCreate(),
            actor_user_id=actor_id,
            actor_role="hr_admin",
            actor_company_id=company_id,
        )

    assert exc_info.value.status_code == 400
    assert locked_status in exc_info.value.message
