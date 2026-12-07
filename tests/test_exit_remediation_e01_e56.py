"""Regression tests for OFC360 Exit Management Remediation (E01-E56)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.exceptions import AppException
from app.schemas.exit import ClearanceUpdate, ExitInterviewCreate, KTCreate, NoticePeriodAdjustmentRequest
from app.services.exit_service import ExitService


def _make_employee(company_id: uuid.UUID, user_id: uuid.UUID | None = None, status: str = "ACTIVE"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        user_id=user_id or uuid.uuid4(),
        company_id=company_id,
        manager_id=None,
        employment_status=status,
        is_deleted=False,
    )


def _make_exit(company_id: uuid.UUID, employee_id: uuid.UUID, status: str = "NOTICE_PERIOD"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        company_id=company_id,
        employee_id=employee_id,
        exit_type="resignation",
        reason="Better Opportunity",
        comments=None,
        resignation_date=date.today() - timedelta(days=5),
        last_working_date=date.today() + timedelta(days=25),
        effective_date=None,
        personal_email="emp@example.com",
        personal_phone="9876543210",
        status=status,
        manager_remarks=None,
        hr_remarks=None,
        notice_period_days_required=30,
        notice_period_days_served=5,
        notice_waived=False,
        notice_buyout=False,
        unpaid_salary_days=0,
        is_deleted=False,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )


def _make_service(exit_obj, actor_employee=None, recipient_employee=None):
    session = MagicMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    repo = MagicMock()
    repo.get_exit_by_id = AsyncMock(return_value=exit_obj)
    repo.upsert_kt = AsyncMock(
        return_value=SimpleNamespace(
            id=uuid.uuid4(),
            exit_id=exit_obj.id,
            handover_to_employee_id=recipient_employee.id if recipient_employee else None,
            handover_notes="Handover complete",
            is_completed=True,
            completion_date=date.today(),
        )
    )

    employee_repo = MagicMock()
    employee_repo.get_by_user_id = AsyncMock(return_value=actor_employee)
    employee_repo.get_by_id = AsyncMock(return_value=recipient_employee)

    return ExitService(session=session, repo=repo, auth_repo=MagicMock(), employee_repo=employee_repo)


@pytest.mark.asyncio
async def test_e18_adjust_notice_period_extension_and_buyout():
    company_id = uuid.uuid4()
    emp = _make_employee(company_id)
    hr_emp = _make_employee(company_id)
    exit_obj = _make_exit(company_id, emp.id, status="NOTICE_PERIOD")
    service = _make_service(exit_obj, actor_employee=hr_emp)

    new_lwd = date.today() + timedelta(days=40)
    payload = NoticePeriodAdjustmentRequest(
        adjustment_type="EXTENSION",
        revised_last_working_date=new_lwd,
        notice_days_served=10,
        reason="Project handover extension approved",
    )
    res = await service.adjust_notice_period(exit_obj.id, payload, actor_user_id=hr_emp.user_id)
    assert res.last_working_date == new_lwd
    assert exit_obj.notice_period_days_served == 10
    assert "[NOTICE_EXTENSION]" in (exit_obj.hr_remarks or "")


@pytest.mark.asyncio
async def test_e18_adjust_notice_period_rejects_terminal_exit():
    company_id = uuid.uuid4()
    emp = _make_employee(company_id)
    hr_emp = _make_employee(company_id)
    exit_obj = _make_exit(company_id, emp.id, status="COMPLETED")
    service = _make_service(exit_obj, actor_employee=hr_emp)

    payload = NoticePeriodAdjustmentRequest(
        adjustment_type="WAIVER",
        reason="Attempted waiver after completion",
    )
    with pytest.raises(AppException) as exc:
        await service.adjust_notice_period(exit_obj.id, payload, actor_user_id=hr_emp.user_id)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_e29_complete_kt_rejects_self_handover():
    company_id = uuid.uuid4()
    emp = _make_employee(company_id)
    exit_obj = _make_exit(company_id, emp.id, status="NOTICE_PERIOD")
    service = _make_service(exit_obj)

    payload = KTCreate(
        replacement_assigned_id=emp.id,
        projects_handed_over="Project Alpha",
        is_completed=True,
    )
    with pytest.raises(AppException) as exc:
        await service.complete_kt(exit_obj.id, payload)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_e29_complete_kt_rejects_cross_tenant_recipient():
    company_a = uuid.uuid4()
    company_b = uuid.uuid4()
    emp_a = _make_employee(company_a)
    emp_b = _make_employee(company_b)
    exit_obj = _make_exit(company_a, emp_a.id, status="NOTICE_PERIOD")
    service = _make_service(exit_obj, recipient_employee=emp_b)

    payload = KTCreate(
        replacement_assigned_id=emp_b.id,
        projects_handed_over="Project Alpha",
        is_completed=True,
    )
    with pytest.raises(AppException) as exc:
        await service.complete_kt(exit_obj.id, payload)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_e06_hr_cannot_approve_own_exit():
    company_id = uuid.uuid4()
    hr_emp = _make_employee(company_id)
    exit_obj = _make_exit(company_id, hr_emp.id, status="PENDING_HR")
    service = _make_service(exit_obj, actor_employee=hr_emp)

    with pytest.raises(AppException) as exc:
        await service.hr_approve(exit_obj.id, remarks="Self approve", actor_user_id=hr_emp.user_id)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_e08_finance_cannot_approve_it_clearance():
    company_id = uuid.uuid4()
    emp = _make_employee(company_id)
    fin_emp = _make_employee(company_id)
    exit_obj = _make_exit(company_id, emp.id, status="CLEARANCE_PENDING")
    service = _make_service(exit_obj, actor_employee=fin_emp)

    payload = ClearanceUpdate(it_clearance=True)
    with pytest.raises(AppException) as exc:
        await service.update_clearance(exit_obj.id, payload, actor_user_id=fin_emp.user_id, actor_role="finance_admin")
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_aud05_exit_interview_rejects_self_and_cross_tenant_interviewer():
    company_a = uuid.uuid4()
    company_b = uuid.uuid4()
    emp_a = _make_employee(company_a)
    hr_b = _make_employee(company_b)
    exit_obj = _make_exit(company_a, emp_a.id, status="CLEARANCE_PENDING")

    payload = ExitInterviewCreate(
        interview_date=date.today(),
        interviewer_name="HR Lead",
        reason_for_leaving="Career growth",
        feedback_for_management="Good",
        would_rejoin=True,
    )

    # Self-interview rejected
    service_self = _make_service(exit_obj, actor_employee=emp_a)
    with pytest.raises(AppException) as exc1:
        await service_self.submit_exit_interview(exit_obj.id, payload, actor_user_id=emp_a.user_id)
    assert exc1.value.status_code == 403

    # Cross-tenant interviewer rejected
    service_cross = _make_service(exit_obj, actor_employee=hr_b)
    with pytest.raises(AppException) as exc2:
        await service_cross.submit_exit_interview(exit_obj.id, payload, actor_user_id=hr_b.user_id)
    assert exc2.value.status_code == 403
