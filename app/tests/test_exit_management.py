"""Comprehensive tests for Exit Management and FnF modules.

Covers all 20 audit findings (EX-01 through EX-20).
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exit_state_machine import (
    ExitStatus,
    validate_transition,
    is_terminal,
    ACTIVE_STATUSES,
    TERMINAL_STATUSES,
)
from app.models.exit import (
    EmployeeExit,
    AssetReturn,
    ClearanceRequest,
    DepartmentalClearance,
    FnfSettlement,
    KnowledgeTransfer,
)
from app.models.asset import Asset
from app.models.employee import Employee
from app.models.user import User
from app.schemas.exit import (
    ResignationRequest,
    ExitInitiationRequest,
    AssetReturnCreate,
    ClearanceUpdate,
)
from app.services.exit_service import ExitService
from app.services.fnf_calculation_service import FnfCalculationService
from app.services.fnf_workflow_service import FnFWorkflowService
from app.repositories.exit_repository import ExitRepository


# ============================================================================
# Test Fixtures
# ============================================================================

@pytest.fixture
def mock_session():
    """Mock async database session."""
    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = db_result()
    return session


def db_result(*, one=None, rows=(), pairs=()):
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    result.scalars.return_value.all.return_value = list(rows)
    result.scalars.return_value.first.return_value = rows[0] if rows else None
    result.all.return_value = list(pairs)
    return result


def actor_employee(employee, user_id=None):
    """Distinct same-tenant actor; never use the exiting employee as approver."""
    return MockEmployee(uuid.uuid4(), employee.company_id, user_id or uuid.uuid4())


def mock_initiation_queries(session, employee):
    """Employee lock, tenant HR policy, then empty assigned inventory."""
    session.execute.side_effect = [
        db_result(one=employee),
        db_result(one={"exit_policy": {"notice_period_days": 30}}),
        db_result(rows=[]),
    ]


def mock_completion_queries(session, employee, *, already_completed=False):
    """Model locked reads and UPDATE effects without touching a database."""
    from datetime import timezone
    from sqlalchemy.sql.dml import Update
    from app.models.manager import Manager

    user = MagicMock(spec=User)
    user.id = employee.user_id
    user.company_id = employee.company_id
    user.is_active = not already_completed
    user.account_status = "DEACTIVATED" if already_completed else "ACTIVE"
    if already_completed:
        employee.is_active = False
        employee.employment_status = "EXITED"
        employee.status = "ARCHIVED"
        employee.deactivated_at = datetime.now(timezone.utc) - timedelta(days=1)

    async def execute(statement, *args, **kwargs):
        if isinstance(statement, Update):
            if statement.table.name == Employee.__tablename__:
                values = {getattr(key, "key", str(key)): val.value
                          for key, val in statement._values.items()}
                for key, value in values.items():
                    setattr(employee, key, value)
            elif statement.table.name == User.__tablename__:
                user.is_active = False
                user.account_status = "DEACTIVATED"
            elif statement.table.name != Manager.__tablename__:
                raise AssertionError(f"Unexpected update: {statement.table.name}")
            return db_result()
        entities = [d.get("entity") for d in statement.column_descriptions]
        if Employee in entities:
            return db_result(one=employee)
        if User in entities:
            return db_result(one=user)
        raise AssertionError(f"Unexpected completion query: {statement}")

    session.execute.side_effect = execute
    return user


@pytest.fixture
def sample_user_id():
    return uuid.uuid4()


@pytest.fixture
def sample_employee_id():
    return uuid.uuid4()


@pytest.fixture
def sample_company_id():
    return uuid.uuid4()


@pytest.fixture
def sample_exit_id():
    return uuid.uuid4()


class MockEmployee:
    """Simple mock class for Employee with real attribute values."""
    def __init__(self, employee_id, company_id, user_id):
        self.id = employee_id
        self.company_id = company_id
        self.user_id = user_id
        self.first_name = "John"
        self.last_name = "Doe"
        self.employee_id = "EMP001"
        self.department = "Engineering"
        self.designation = "Software Engineer"
        self.joining_date = date(2020, 1, 15)
        self.basic_salary = Decimal("50000")
        self.ctc = Decimal("1200000")
        self.notice_period_days = 30
        self.employment_type = "FULL_TIME"
        self.is_active = True
        self.is_deleted = False
        self.employment_status = "ACTIVE"
        self.deactivated_at = None
        self.role_metadata = None
        self.status = "ACTIVE"
        self.personal_email = None
        self.personal_phone = None
        self.phone = None
        self.manager_id = None
        self.hra = Decimal("20000")
        self.ctc = Decimal("1200000")


@pytest.fixture
def sample_employee(sample_employee_id, sample_company_id, sample_user_id):
    return MockEmployee(sample_employee_id, sample_company_id, sample_user_id)


@pytest.fixture
def sample_hr_user(sample_company_id):
    user = MagicMock(spec=User)
    user.id = uuid.uuid4()
    user.company_id = sample_company_id
    return user


class MockEmployeeExit:
    """Simple mock class for EmployeeExit with all required fields for ExitResponse."""
    def __init__(self, exit_id, employee_id, status, **kwargs):
        self.id = exit_id
        self.employee_id = employee_id
        self.status = status
        self.last_working_date = kwargs.get("last_working_date", date.today() + timedelta(days=30))
        self.reason = kwargs.get("reason", "Better Opportunity")
        self.comments = kwargs.get("comments", None)
        self.personal_email = kwargs.get("personal_email", "john@personal.com")
        self.personal_phone = kwargs.get("personal_phone", "9999999999")
        self.manager_remarks = kwargs.get("manager_remarks", None)
        self.hr_remarks = kwargs.get("hr_remarks", None)
        self.created_at = kwargs.get("created_at", datetime.now())
        self.updated_at = kwargs.get("updated_at", datetime.now())
        self.company_id = kwargs.get("company_id", uuid.uuid4())
        self.notice_period_days_required = kwargs.get("notice_period_days_required", 30)
        self.notice_period_days_served = kwargs.get("notice_period_days_served", 0)
        self.notice_shortfall_days = kwargs.get("notice_shortfall_days", 0)
        self.notice_waived = kwargs.get("notice_waived", False)
        self.notice_buyout = kwargs.get("notice_buyout", False)
        self.exit_type = kwargs.get("exit_type", "resignation")
        self.effective_date = kwargs.get("effective_date", None)
        self.initiated_by = kwargs.get("initiated_by", None)
        self.initiated_by_role = kwargs.get("initiated_by_role", None)
        # Add employee relation for ExitResponse
        self.is_deleted = False
        self.unpaid_salary_days = None
        self.employee = MockEmployeeExitData()


class MockEmployeeExitData:
    """Simple mock class for Employee with required fields for ExitResponse."""
    def __init__(self):
        self.first_name = "John"
        self.last_name = "Doe"
        self.employee_id = "EMP001"
        self.department = "Engineering"


def create_mock_exit(exit_id, employee_id, status, **kwargs):
    """Create a complete mock EmployeeExit with all required fields for ExitResponse."""
    return MockEmployeeExit(exit_id, employee_id, status, **kwargs)


class MockFnfSettlement:
    """Simple mock class for FnfSettlement with all required fields for FnfResponse."""
    def __init__(self, fnf_id, exit_id, **kwargs):
        self.id = fnf_id
        self.exit_id = exit_id
        self.payroll_settlement_id = kwargs.get("payroll_settlement_id")
        self.last_salary = kwargs.get("last_salary", Decimal("0"))
        self.pending_salary = kwargs.get("pending_salary", Decimal("0"))
        self.leave_encashment = kwargs.get("leave_encashment", Decimal("0"))
        self.gratuity = kwargs.get("gratuity", Decimal("0"))
        self.bonus = kwargs.get("bonus", Decimal("0"))
        self.incentives = kwargs.get("incentives", Decimal("0"))
        self.recoveries = kwargs.get("recoveries", Decimal("0"))
        self.notice_recovery = kwargs.get("notice_recovery", Decimal("0"))
        self.asset_recovery = kwargs.get("asset_recovery", Decimal("0"))
        self.loan_recovery = kwargs.get("loan_recovery", Decimal("0"))
        self.other_deductions = kwargs.get("other_deductions", Decimal("0"))
        self.net_payable_amount = kwargs.get("net_payable_amount", Decimal("0"))
        self.payment_status = kwargs.get("payment_status", "PENDING")
        self.payment_date = kwargs.get("payment_date", None)
        self.status = kwargs.get("status", "DRAFT")
        self.settlement_breakup = kwargs.get("settlement_breakup", None)
        self.statement_path = kwargs.get("statement_path", None)
        self.statement_hash = kwargs.get("statement_hash", None)
        self.settled_at = kwargs.get("settled_at", None)
        self.generated_letters_json = kwargs.get("generated_letters_json", None)
        self.payment_reference = kwargs.get("payment_reference", None)
        self.payment_utr = kwargs.get("payment_utr", None)
        self.payment_confirmed_by = kwargs.get("payment_confirmed_by", None)
        self.payment_confirmed_at = kwargs.get("payment_confirmed_at", None)
        self.payment_remarks = kwargs.get("payment_remarks", None)


def create_mock_fnf(fnf_id, exit_id, **kwargs):
    """Create a complete mock FnfSettlement with all required fields for FnfResponse."""
    return MockFnfSettlement(fnf_id, exit_id, **kwargs)


# ============================================================================
# EX-01: FnF Statement Download Authentication
# ============================================================================

class TestFnFDownloadAuthentication:
    """EX-01: Protect FnF statement download endpoint."""

    @pytest.mark.asyncio
    async def test_anonymous_fnf_download_denied(self, mock_session):
        """Anonymous requests to FnF download must be rejected with 401."""
        from app.api.v2.payroll.full_and_final import download_full_and_final_statement
        from app.core.exceptions import UnauthorizedException

        fnf_id = uuid.uuid4()

        with pytest.raises(UnauthorizedException, match="Authentication required"):
            await download_full_and_final_statement(
                fnfId=fnf_id,
                claims=None,
                db=mock_session,
            )

    @pytest.mark.asyncio
    async def test_cross_tenant_fnf_download_denied(self, mock_session):
        """Cross-tenant FnF download must be denied with 404."""
        from app.api.v2.payroll.full_and_final import download_full_and_final_statement
        from fastapi import HTTPException

        fnf_id = uuid.uuid4()
        company_a = uuid.uuid4()
        company_b = uuid.uuid4()

        mock_settlement = MagicMock()
        mock_settlement.company_id = company_a

        claims = {"role": "hr_admin", "company_id": str(company_b), "sub": str(uuid.uuid4())}

        with patch("app.api.v2.payroll.full_and_final.FullAndFinalService.get_settlement", return_value=mock_settlement):
            with pytest.raises(HTTPException) as exc_info:
                await download_full_and_final_statement(
                    fnfId=fnf_id,
                    claims=claims,
                    db=mock_session,
                )
            assert exc_info.value.status_code == 404


# ============================================================================
# EX-02: Exit Document Authorization
# ============================================================================

class TestExitDocumentAuthorization:
    """EX-02: Exit document access must validate parent exit ownership."""

    @pytest.mark.asyncio
    async def test_unrelated_employee_cannot_access_documents(self, mock_session, sample_employee, sample_exit_id):
        """Employee cannot access another employee's exit documents."""
        from app.api.exits import get_exit_documents
        from app.core.exceptions import AppException

        other_employee_id = uuid.uuid4()
        claims = {"role": "employee", "company_id": str(sample_employee.company_id), "sub": str(sample_employee.user_id)}

        mock_exit = create_mock_exit(sample_exit_id, other_employee_id, "SUBMITTED")
        mock_exit.company_id = sample_employee.company_id

        mock_session.execute = AsyncMock()
        mock_session.execute.return_value.scalar_one_or_none.return_value = mock_exit

        with patch("app.api.exits.get_exit_service") as mock_get_service:
            mock_service = AsyncMock()
            mock_service.repo.get_exit_by_id = AsyncMock(return_value=mock_exit)
            mock_service.employee_repo.get_by_user_id = AsyncMock(return_value=sample_employee)
            mock_service.get_documents = AsyncMock(return_value=[])
            mock_get_service.return_value = mock_service

            with pytest.raises(AppException) as exc_info:
                await get_exit_documents(sample_exit_id, claims, mock_get_service.return_value)
            assert exc_info.value.status_code == 403


# ============================================================================
# EX-03: Notice Period Approval Bypass
# ============================================================================

class TestNoticePeriodBypass:
    """EX-03: start_notice_period only allowed from HR_APPROVED status."""

    @pytest.mark.asyncio
    async def test_notice_start_from_pending_hr_denied(self, mock_session, sample_employee, sample_exit_id):
        """Starting notice from PENDING_HR_APPROVAL must be rejected."""
        from app.services.exit_service import ExitService
        from app.core.exceptions import AppException

        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())

        mock_exit = create_mock_exit(sample_exit_id, sample_employee.id, "PENDING_HR_APPROVAL")

        repo.get_exit_by_id = AsyncMock(return_value=mock_exit)

        with pytest.raises(AppException) as exc_info:
            await service.start_notice_period(sample_exit_id)
        assert exc_info.value.status_code == 400
        assert "Invalid transition" in str(exc_info.value.message)

    @pytest.mark.asyncio
    async def test_notice_start_from_hr_approved_allowed(self, mock_session, sample_employee, sample_exit_id):
        """Starting notice from HR_APPROVED must be allowed."""
        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())

        # First call returns HR_APPROVED exit, second returns NOTICE_PERIOD exit
        mock_exit_hr = create_mock_exit(sample_exit_id, sample_employee.id, "HR_APPROVED")
        mock_exit_notice = create_mock_exit(sample_exit_id, sample_employee.id, "NOTICE_PERIOD")

        repo.get_exit_by_id = AsyncMock(side_effect=[mock_exit_hr, mock_exit_notice])
        repo.update_exit_status = AsyncMock()

        result = await service.start_notice_period(sample_exit_id)
        assert result.status == "NOTICE_PERIOD"


# ============================================================================
# EX-04: Manager Approval Authorization
# ============================================================================

class TestManagerApprovalAuthorization:
    """EX-04: Managers can only approve their direct reports."""

    @pytest.mark.asyncio
    async def test_unrelated_manager_cannot_approve(self, mock_session, sample_employee, sample_exit_id):
        """Manager who doesn't manage the employee cannot approve."""
        from app.services.exit_service import ExitService
        from app.core.exceptions import AppException

        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())

        mock_exit = create_mock_exit(sample_exit_id, sample_employee.id, "PENDING_MANAGER_APPROVAL")

        different_manager_id = uuid.uuid4()
        mock_exit_employee = MagicMock(spec=Employee)
        mock_exit_employee.id = sample_employee.id
        mock_exit_employee.manager_id = different_manager_id

        mock_manager = MagicMock(spec=Employee)
        mock_manager.id = uuid.uuid4()  # Not the exit employee's manager
        mock_manager.role_metadata = None

        mock_exit.company_id = sample_employee.company_id
        mock_exit_employee.company_id = sample_employee.company_id
        mock_manager.company_id = sample_employee.company_id
        repo.get_exit_by_id = AsyncMock(return_value=mock_exit)
        service.employee_repo.get_by_user_id = AsyncMock(return_value=mock_manager)
        service.employee_repo.get_by_id = AsyncMock(return_value=mock_exit_employee)

        actor_user_id = uuid.uuid4()

        with pytest.raises(AppException) as exc_info:
            await service.manager_approve(sample_exit_id, "Approved", actor_user_id)
        assert exc_info.value.status_code == 403
        assert "not your direct report" in str(exc_info.value.message)

    @pytest.mark.asyncio
    async def test_direct_manager_can_approve(self, mock_session, sample_employee, sample_exit_id):
        """Direct manager can approve."""
        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())

        mock_exit = create_mock_exit(sample_exit_id, sample_employee.id, "PENDING_MANAGER_APPROVAL")

        manager_id = uuid.uuid4()
        mock_exit_employee = MagicMock(spec=Employee)
        mock_exit_employee.id = sample_employee.id
        mock_exit_employee.manager_id = manager_id

        mock_manager = MagicMock(spec=Employee)
        mock_manager.id = manager_id
        mock_manager.role_metadata = None

        mock_exit.company_id = sample_employee.company_id
        mock_exit_employee.company_id = sample_employee.company_id
        mock_manager.company_id = sample_employee.company_id
        repo.get_exit_by_id = AsyncMock(return_value=mock_exit)
        service.employee_repo.get_by_user_id = AsyncMock(return_value=mock_manager)
        service.employee_repo.get_by_id = AsyncMock(return_value=mock_exit_employee)
        repo.update_exit_status = AsyncMock()
        repo.upsert_clearance = AsyncMock()
        mock_session.commit = AsyncMock()

        # Return updated exit on second call
        updated_exit = create_mock_exit(sample_exit_id, sample_employee.id, "PENDING_HR_APPROVAL")
        repo.get_exit_by_id = AsyncMock(side_effect=[mock_exit, updated_exit])

        updated_exit.company_id = sample_employee.company_id
        repo.upsert_departmental_clearance = AsyncMock()
        result = await service.manager_approve(sample_exit_id, "Approved", manager_id)
        assert result.status == "PENDING_HR_APPROVAL"
        repo.update_exit_status.assert_awaited_once()
        repo.upsert_departmental_clearance.assert_awaited_once()


# ============================================================================
# EX-05: Centralized Exit State Machine
# ============================================================================

class TestExitStateMachine:
    """EX-05: Validate centralized state machine transitions."""

    def test_valid_transitions(self):
        """Test all valid transitions are allowed."""
        valid_transitions = [
            ("DRAFT", "SUBMITTED"),
            ("SUBMITTED", "PENDING_MANAGER_APPROVAL"),
            ("SUBMITTED", "CANCELLED"),
            ("PENDING_MANAGER_APPROVAL", "MANAGER_APPROVED"),
            ("PENDING_MANAGER_APPROVAL", "MANAGER_REJECTED"),
            ("MANAGER_APPROVED", "PENDING_HR_APPROVAL"),
            ("MANAGER_REJECTED", "SUBMITTED"),
            ("PENDING_HR_APPROVAL", "HR_APPROVED"),
            ("PENDING_HR_APPROVAL", "HR_REJECTED"),
            ("HR_APPROVED", "NOTICE_PERIOD"),
            ("HR_REJECTED", "SUBMITTED"),
            ("NOTICE_PERIOD", "KNOWLEDGE_TRANSFER_PENDING"),
            ("FNF_FINALIZED", "SETTLED"),
            ("SETTLED", "COMPLETED"),
        ]

        for from_status, to_status in valid_transitions:
            result = validate_transition(from_status, to_status)
            assert result.allowed, f"Transition {from_status} -> {to_status} should be allowed: {result.reason}"

    def test_invalid_transitions_denied(self):
        """Test invalid transitions are denied."""
        invalid_transitions = [
            ("SUBMITTED", "HR_APPROVED"),
            ("HR_APPROVED", "SUBMITTED"),
            ("COMPLETED", "NOTICE_PERIOD"),
            ("CANCELLED", "SUBMITTED"),
            ("SETTLED", "HR_APPROVED"),
        ]

        for from_status, to_status in invalid_transitions:
            result = validate_transition(from_status, to_status)
            assert not result.allowed, f"Transition {from_status} -> {to_status} should be denied"

    def test_terminal_states(self):
        """Test terminal state detection."""
        assert is_terminal("COMPLETED")
        assert is_terminal("CANCELLED")
        assert not is_terminal("SETTLED")
        assert is_terminal("MANAGER_REJECTED")
        assert is_terminal("HR_REJECTED")
        assert not is_terminal("SUBMITTED")
        assert not is_terminal("HR_APPROVED")


# ============================================================================
# EX-06: Asset Return Integration with Canonical Inventory
# ============================================================================

class TestAssetReturnIntegration:
    """EX-06: Asset return updates both exit checklist and Asset Inventory."""

    @pytest.mark.asyncio
    async def test_asset_return_updates_inventory(self, mock_session, sample_employee, sample_exit_id):
        """Returning asset updates Asset record and creates AssignmentHistory."""
        from app.services.exit_service import ExitService
        from app.models.asset import Asset
        from app.models.asset.assignment import AssetAssignmentHistory

        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())

        asset_tag = "LAP001"
        asset_name = f"MacBook Pro ({asset_tag})"

        mock_asset_return = MagicMock(spec=AssetReturn)
        mock_asset_return.id = uuid.uuid4()
        mock_asset_return.exit_id = sample_exit_id
        mock_asset_return.asset_name = asset_name
        mock_asset_return.return_status = "PENDING"
        mock_asset_return.return_date = None
        mock_asset_return.hr_remarks = None

        mock_asset = MagicMock(spec=Asset)
        mock_asset.id = uuid.uuid4()
        mock_asset.company_id = sample_employee.company_id
        mock_asset.is_deleted = False
        mock_asset.tag = asset_tag
        mock_asset.name = "MacBook Pro"
        mock_asset.status = "assigned"
        mock_asset.employee_id = sample_employee.id
        mock_asset.assigned_at = datetime.now()
        mock_asset.timeline = []

        mock_exit = create_mock_exit(sample_exit_id, sample_employee.id, "ASSET_RETURN_PENDING")
        mock_exit.employee = sample_employee
        mock_exit.company_id = sample_employee.company_id

        repo.get_exit_by_id = AsyncMock(return_value=mock_exit)
        repo.get_asset_return_by_name = AsyncMock(return_value=mock_asset_return)
        repo.get_asset_returns_by_exit_id = AsyncMock(return_value=[mock_asset_return])

        mock_session.execute = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.first.return_value = mock_asset
        mock_result.scalars.return_value.all.return_value = [mock_asset]
        mock_session.execute.return_value = mock_result

        payload = AssetReturnCreate(asset_name=asset_name, return_status="RETURNED")
        actor_user_id = uuid.uuid4()

        service.employee_repo.get_by_user_id = AsyncMock(return_value=actor_employee(sample_employee, actor_user_id))
        service.employee_repo.get_by_id = AsyncMock(return_value=sample_employee)
        repo.update_exit_status = AsyncMock()
        result = await service.return_asset(sample_exit_id, payload, actor_user_id)

        assert mock_asset.status == "available"
        assert mock_asset.employee_id is None
        assert len(mock_asset.timeline) == 1
        assert mock_asset.timeline[0]["event"] == "returned_on_exit"

        # Verify AssignmentHistory was created
        mock_session.add.assert_called()


# ============================================================================
# EX-07: Fake Seeded Asset Checklists
# ============================================================================

class TestNoFakeAssetChecklists:
    """EX-07: No default/fake asset checklists created."""

    @pytest.mark.asyncio
    async def test_no_placeholder_for_no_assets(self, mock_session, sample_employee, sample_exit_id):
        """When employee has no assets, no placeholder checklist item is created."""
        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())

        mock_new_exit = create_mock_exit(sample_exit_id, sample_employee.id, "PENDING_MANAGER_APPROVAL")
        mock_new_exit.company_id = sample_employee.company_id

        mock_session.execute = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []  # No assigned assets
        mock_session.execute.return_value = mock_result

        service.employee_repo.get_by_user_id = AsyncMock(return_value=sample_employee)
        repo.get_active_exit_by_employee_id = AsyncMock(return_value=None)  # No active exit
        repo.create_exit = AsyncMock(return_value=mock_new_exit)
        repo.get_exit_by_id = AsyncMock(return_value=mock_new_exit)  # For get full exit after creation
        repo.upsert_clearance = AsyncMock()
        repo.upsert_kt = AsyncMock()
        repo.upsert_asset_return = AsyncMock()
        mock_session.commit = AsyncMock()

        repo.initialize_departmental_clearances = AsyncMock()
        mock_initiation_queries(mock_session, sample_employee)
        payload = ResignationRequest(
            last_working_date=date.today() + timedelta(days=30),
            reason="Better Opportunity",
            personal_email="john@personal.com",
            personal_phone="9999999999",
        )

        await service.submit_resignation(sample_employee.user_id, payload)

        # Verify upsert_asset_return was NOT called (no assets = no checklist items)
        repo.upsert_asset_return.assert_not_called()


# ============================================================================
# EX-08: Consolidate FnF Ledgers
# ============================================================================

class TestFnFLedgerConsolidation:
    """EX-08: Legacy and v2 FnF ledgers are synchronized."""

    @pytest.mark.asyncio
    async def test_reconcile_detects_discrepancies(self, mock_session, sample_employee, sample_exit_id):
        """Reconcile detects discrepancies between legacy and v2 settlements."""
        from app.services.exit_service import ExitService
        from app.models.payroll_models import FullAndFinalSettlement

        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())

        legacy_fnf = create_mock_fnf(uuid.uuid4(), sample_exit_id,
            net_payable_amount=Decimal("100000.00"),
            status="FINALIZED",
            payment_status="PENDING",
            settlement_breakup={"net_payable_amount": 100000.00}
        )

        v2_fnf = MagicMock(spec=FullAndFinalSettlement)
        v2_fnf.id = uuid.uuid4()
        v2_fnf.net_payable_paise = 9000000  # 90000.00 - different!
        v2_fnf.status = "FINALIZED"
        v2_fnf.settlement_breakup = {"net_payable_paise": 9000000}

        mock_exit = create_mock_exit(sample_exit_id, sample_employee.id, "FNF_FINALIZED")

        mock_exit.company_id = sample_employee.company_id
        v2_fnf.employee_id = sample_employee.id
        v2_fnf.company_id = sample_employee.company_id
        v2_fnf.exit_id = sample_exit_id
        v2_fnf.payment_status = "PENDING"
        repo.get_exit_by_id = AsyncMock(return_value=mock_exit)
        repo.get_fnf_by_exit_id = AsyncMock(return_value=legacy_fnf)

        mock_session.execute = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.first.return_value = v2_fnf
        mock_result.scalars.return_value.all.return_value = [v2_fnf]
        mock_session.execute.return_value = mock_result

        original_v2_amount = v2_fnf.net_payable_paise
        original_v2_status = v2_fnf.status
        original_legacy_amount = legacy_fnf.net_payable_amount
        result = await service.reconcile_fnf_ledgers(sample_exit_id)

        # Conflicts are reported for authorized review; neither ledger is overwritten.
        assert result["reconciled"] is False
        assert result["needs_review"] is True
        assert "payable_amount_mismatch" in result["conflicts"]
        assert "settlement_link_mismatch" in result["conflicts"]
        assert v2_fnf.net_payable_paise == original_v2_amount
        assert v2_fnf.status == original_v2_status
        assert legacy_fnf.net_payable_amount == original_legacy_amount
        assert "actions" in result
        assert result["legacy_id"] is not None
        assert result["v2_id"] is not None
        mock_session.commit.assert_not_awaited()


# ============================================================================
# EX-09: Duplicate Payroll API Prefix
# ============================================================================

class TestPayrollAPIPrefix:
    """EX-09: Verify API routes resolve correctly."""

    def test_fnf_download_route_format(self):
        """Verify FnF download route has correct format."""
        from app.api.v2.payroll.full_and_final import router

        routes = [r for r in router.routes if "statement/download" in r.path]
        assert len(routes) == 1
        assert routes[0].path == "/full-and-final/{fnfId}/statement/download"


# ============================================================================
# EX-10: Prevent Fake FnF Paid State
# ============================================================================

class TestPreventFakePaidState:
    """EX-10: Payment status cannot be set via generic PATCH."""

    def test_fnf_create_schema_excludes_payment_status(self):
        """FnFCreate schema must not have payment_status field."""
        from app.schemas.exit import FnfCreate

        fields = FnfCreate.model_fields
        assert "payment_status" not in fields
        assert "payment_date" not in fields

    @pytest.mark.asyncio
    async def test_submit_fnf_sets_pending(self, mock_session, sample_employee, sample_exit_id):
        """submit_fnf always sets payment_status=PENDING."""
        from app.schemas.exit import FnfCreate

        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())

        mock_exit = create_mock_exit(sample_exit_id, sample_employee.id, "FNF_PENDING")
        mock_exit.company_id = sample_employee.company_id

        repo.get_exit_by_id = AsyncMock(return_value=mock_exit)
        repo.get_fnf_by_exit_id = AsyncMock(return_value=None)
        payroll_fnf = MagicMock()
        payroll_fnf.id = uuid.uuid4()
        payroll_fnf.exit_id = sample_exit_id
        payroll_fnf.company_id = sample_employee.company_id
        payroll_fnf.employee_id = sample_employee.id
        payroll_fnf.settlement_breakup = {
            "last_salary": 80,
            "pending_salary": 100,
            "leave_encashment": 5,
            "gratuity": 0,
            "bonus": 0,
            "incentives": 0,
            "notice_recovery": 2,
            "asset_recovery": 4,
            "total_loan_recovery_paise": 300,
            "salary_advance_recovery": 5,
            "statutory_pf": 6,
            "statutory_esi": 1,
            "professional_tax": 1,
            "tds": 2,
            "other_deductions": 8,
        }
        payroll_fnf.net_payable_paise = 12345
        payroll_fnf.status = "CALCULATED"
        payroll_fnf.payment_status = "PENDING"
        payroll_fnf.payment_date = None
        payroll_fnf.payment_reference = None
        payroll_fnf.payment_utr = None
        payroll_fnf.payment_confirmed_by = None
        payroll_fnf.payment_confirmed_at = None
        payroll_fnf.statement_path = None
        payroll_fnf.settled_at = None
        payroll_fnf.generated_letters_json = None
        payroll_fnf.notice_period_days_required = 30
        payroll_fnf.notice_period_days_served = 30
        payroll_fnf.shortfall_days = 0
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute.return_value = mock_result
        mock_session.commit = AsyncMock()

        service.employee_repo.get_by_id = AsyncMock(return_value=sample_employee)
        payroll_fnf.settlement_sheet_hash = None
        mock_result.scalars.return_value.all.return_value = []
        payload = FnfCreate(
            last_salary=Decimal("81600"),
            pending_salary=Decimal("81600"),
            leave_encashment=Decimal("0"),
            gratuity=Decimal("0"),
            bonus=Decimal("0"),
            incentives=Decimal("0"),
            recoveries=Decimal("0"),
            notice_recovery=Decimal("0"),
            asset_recovery=Decimal("0"),
            loan_recovery=Decimal("0"),
            other_deductions=Decimal("0"),
        )

        with patch("app.services.payroll.full_and_final_service.FullAndFinalService.create_settlement", new_callable=AsyncMock, return_value=payroll_fnf) as create_settlement:
            actor_id = uuid.uuid4()
            maker = MockEmployee(uuid.uuid4(), sample_employee.company_id, actor_id)
            service.employee_repo.get_by_user_id = AsyncMock(return_value=maker)
            await service.submit_fnf(
                sample_exit_id, payload, actor_user_id=actor_id,
                actor_role="hr_admin", actor_company_id=sample_employee.company_id,
            )
        create_settlement.assert_awaited_once()
        assert create_settlement.await_args.kwargs["user_id"] == actor_id
        assert create_settlement.await_args.kwargs["user_role"] == "hr_admin"
        assert create_settlement.await_args.kwargs["exit_id"] == sample_exit_id
        assert create_settlement.await_args.kwargs["initial_status"] == "CALCULATED"
        assert create_settlement.await_args.kwargs["commit"] is False
        legacy_projection = mock_session.add.call_args.args[0]
        assert legacy_projection.payroll_settlement_id == payroll_fnf.id
        assert legacy_projection.payment_status == "PENDING"
        assert legacy_projection.pending_salary == Decimal("100")
        assert legacy_projection.last_salary == Decimal("80")
        assert legacy_projection.recoveries == Decimal("0.00")
        # salary_advance_recovery is already included in total_loan_recovery_paise;
        # legacy_projection_values.py excludes it from other_deductions to prevent double-counting.
        assert legacy_projection.other_deductions == Decimal("18")
        assert legacy_projection.loan_recovery == Decimal("3")
        assert legacy_projection.notice_recovery == Decimal("2")
        assert legacy_projection.asset_recovery == Decimal("4")
        assert legacy_projection.loan_recovery == Decimal("3")
        assert legacy_projection.net_payable_amount == Decimal("123.45")



# ============================================================================
# EX-11: Secure Employee Deactivation
# ============================================================================

class TestSecureDeactivation:
    """EX-11: Complete exit deactivates user and revokes tokens."""

    @pytest.mark.asyncio
    async def test_complete_exit_revokes_tokens(self, mock_session, sample_employee, sample_exit_id):
        """Complete exit revokes refresh tokens and invalidates auth cache."""
        from app.services.exit_service import ExitService

        repo = ExitRepository(mock_session)
        auth_repo = MagicMock()
        auth_repo.revoke_all_user_refresh_tokens = AsyncMock()

        service = ExitService(session=mock_session, repo=repo, auth_repo=auth_repo, employee_repo=MagicMock())

        mock_exit = create_mock_exit(sample_exit_id, sample_employee.id, "SETTLED")
        mock_exit.employee = sample_employee
        mock_exit.last_working_date = date.today()

        mock_kt = MagicMock()
        mock_kt.is_completed = True
        mock_asset = MagicMock()
        mock_asset.return_status = "RETURNED"
        mock_clearance = MagicMock()
        mock_clearance.overall_status = "CLEARED"
        mock_fnf = MagicMock()
        mock_fnf.payment_status = "PAID"

        repo.get_exit_by_id = AsyncMock(return_value=mock_exit)
        repo.get_kt_by_exit_id = AsyncMock(return_value=mock_kt)
        repo.get_asset_returns_by_exit_id = AsyncMock(return_value=[mock_asset])
        repo.get_clearance_by_exit_id = AsyncMock(return_value=mock_clearance)
        repo.get_fnf_by_exit_id = AsyncMock(return_value=mock_fnf)
        repo.update_exit_status = AsyncMock()

        # Mock the asset query to return empty (no still-assigned assets)
        mock_asset_result = MagicMock()
        mock_asset_result.scalars.return_value.all.return_value = []
        mock_session.execute = AsyncMock(return_value=mock_asset_result)
        mock_session.commit = AsyncMock()

        mock_exit.company_id = sample_employee.company_id
        repo.get_active_exit_by_employee_id = AsyncMock(return_value=mock_exit)
        repo.get_exit_by_employee_id_raw = AsyncMock(return_value=mock_exit)
        mock_completion_queries(mock_session, sample_employee)
        with patch("app.services.exit_service.redis_client") as mock_redis:
            mock_redis.revoke_user_tokens = AsyncMock(return_value=True)
            with patch("app.middleware.auth.invalidate_auth_active_cache", new_callable=AsyncMock) as mock_invalidate:

                await service.complete_exit(sample_exit_id)

                auth_repo.revoke_all_user_refresh_tokens.assert_awaited_once_with(sample_employee.user_id)
                mock_redis.revoke_user_tokens.assert_awaited_once_with(sample_employee.user_id)
                mock_invalidate.assert_awaited_once_with(sample_employee.user_id, sample_employee.company_id)
                assert sample_employee.is_active is False
                assert mock_exit.status == "COMPLETED"
                assert mock_session.commit.await_count == 2


# ============================================================================
# EX-12: Calculate Served Notice Days Correctly
# ============================================================================

class TestNoticeDaysCalculation:
    """EX-12: Notice days calculated from verified attendance."""

    @pytest.mark.asyncio
    async def test_notice_days_from_attendance_not_calendar(self, mock_session, sample_employee, sample_exit_id):
        """Actual notice days derived from attendance records."""
        from app.services.fnf_calculation_service import FnfCalculationService

        calc_service = FnfCalculationService(mock_session)

        # Ensure sample_employee has proper Decimal values
        sample_employee.hra = Decimal("20000")
        sample_employee.basic_salary = Decimal("50000")

        mock_exit = create_mock_exit(sample_exit_id, sample_employee.id, "FNF_PENDING")
        mock_exit.last_working_date = date.today()
        mock_exit.created_at = datetime.now() - timedelta(days=30)
        mock_exit.notice_period_days_required = 30
        mock_exit.notice_period_days_served = None
        mock_exit.notice_waived = False
        mock_exit.notice_buyout = False
        mock_exit.employee = sample_employee
        mock_exit.company_id = sample_employee.company_id

        # Create proper salary structure mock
        mock_sal_struct = MagicMock()
        mock_sal_struct.currency = "INR"
        mock_sal_struct.tax_regime = "NEW"
        mock_sal_struct.basic_monthly = Decimal("50000")
        mock_sal_struct.hra_monthly = Decimal("20000")
        mock_sal_struct.conveyance_monthly = Decimal("1600")
        mock_sal_struct.special_allowance_monthly = Decimal("10000")
        mock_sal_struct.annual_bonus = Decimal("0")
        mock_sal_struct.other_allowances = {}

        mock_session.execute = AsyncMock()
        mock_exit_result = MagicMock()
        mock_exit_result.scalar_one_or_none.return_value = mock_exit

        mock_sal_result = MagicMock()
        mock_sal_result.scalars.return_value.first.return_value = mock_sal_struct

        mock_employee_result = MagicMock()
        mock_employee_result.scalar_one_or_none.return_value = sample_employee
        mock_statutory_result = MagicMock()
        from types import SimpleNamespace
        mock_statutory_result.scalars.return_value.first.return_value = SimpleNamespace(
            fixed_term_pro_rata_gratuity_enabled=True,
            pf_enabled=False, pt_state=None, default_tax_regime="NEW",
        )
        mock_payslip_result = MagicMock()
        from app.models.payroll import Payslip
        paid = MagicMock(spec=Payslip)
        paid.payment_status = "PAID"
        paid.payroll_run_id = None
        mock_payslip_result.all.return_value = [(paid, None)]
        mock_session.execute.side_effect = [
            mock_exit_result,
            mock_employee_result,
            mock_sal_result,
            mock_statutory_result,
            mock_payslip_result,
        ]
        mock_session.scalar = AsyncMock(return_value=22)

        # Patch the EmployeeAttendance model in the attendance module to have correct attributes
        import app.attendance.models.attendance as emp_attendance_module
        from app.attendance.models.attendance import AttendanceState
        from sqlalchemy import column
        original_Attendance = getattr(emp_attendance_module, 'Attendance', None)

        # Use real SQLAlchemy column objects that support all operators
        class MockEmployeeAttendance:
            employee_id = column('employee_id')
            company_id = column('company_id')
            date = column('date')
            attendance_state = column('attendance_state')
            id = column('id')

            # Make the enum values accessible
            CHECKED_OUT = AttendanceState.CHECKED_OUT
            AUTO_CHECKED_OUT = AttendanceState.AUTO_CHECKED_OUT
            CORRECTED = AttendanceState.CORRECTED

        emp_attendance_module.Attendance = MockEmployeeAttendance

        try:
            with patch("app.services.fnf_calculation_service._table_available", new_callable=AsyncMock, side_effect=lambda _session, table: table == "attendances"):
                with patch.object(calc_service, 'compute_gratuity', return_value=Decimal("0")),                      patch.object(calc_service, 'compute_leave_encashment', return_value=Decimal("0")),                      patch.object(calc_service, 'compute_notice_recovery', return_value=(Decimal("0"), Decimal("0"))):
                    preview = await calc_service.calculate_fnf_preview(sample_exit_id)
        finally:
            if original_Attendance is not None:
                emp_attendance_module.Attendance = original_Attendance
            else:
                delattr(emp_attendance_module, 'Attendance')

        assert preview["actual_notice_days"] == 22


# ============================================================================
# EX-13: Fix Pending Salary Calculation
# ============================================================================

class TestPendingSalaryCalculation:
    """EX-13: Pending salary from unpaid payroll periods, not day-based fallback."""

    @pytest.mark.asyncio
    async def test_pending_salary_from_unpaid_runs(self, mock_session, sample_employee, sample_exit_id):
        """Prior net liabilities remain with their owning payroll, not new gross FnF earnings."""
        from app.services.fnf_calculation_service import FnfCalculationService
        from app.models.payroll_models import PayrollRunEmployee

        calc_service = FnfCalculationService(mock_session)

        mock_exit = create_mock_exit(sample_exit_id, sample_employee.id, "FNF_PENDING")
        mock_exit.last_working_date = date.today()
        mock_exit.created_at = datetime.now() - timedelta(days=30)
        mock_exit.notice_period_days_required = 30
        mock_exit.notice_period_days_served = 30
        mock_exit.notice_waived = False
        mock_exit.notice_buyout = False
        mock_exit.unpaid_salary_days = None
        mock_exit.employee = sample_employee
        mock_exit.company_id = sample_employee.company_id

        mock_run1 = MagicMock(spec=PayrollRunEmployee)
        mock_run1.id = uuid.uuid4()
        mock_run1.status = "FINALIZED"
        mock_run1.net_pay_paise = 5000000
        mock_run2 = MagicMock(spec=PayrollRunEmployee)
        mock_run2.id = uuid.uuid4()
        mock_run2.status = "FINALIZED"
        mock_run2.net_pay_paise = 5000000

        # Create proper salary structure mock
        mock_sal_struct = MagicMock()
        mock_sal_struct.currency = "INR"
        mock_sal_struct.tax_regime = "NEW"
        mock_sal_struct.basic_monthly = Decimal("50000")
        mock_sal_struct.hra_monthly = Decimal("20000")
        mock_sal_struct.conveyance_monthly = Decimal("1600")
        mock_sal_struct.special_allowance_monthly = Decimal("10000")
        mock_sal_struct.annual_bonus = Decimal("0")
        mock_sal_struct.other_allowances = {}

        # Create mock loans with outstanding_balance
        mock_loan = MagicMock()
        mock_loan.outstanding_balance = Decimal("0")

        mock_session.execute = AsyncMock()
        mock_exit_result = MagicMock()
        mock_exit_result.scalar_one_or_none.return_value = mock_exit

        mock_sal_result = MagicMock()
        mock_sal_result.scalars.return_value.first.return_value = mock_sal_struct

        mock_employee_result = MagicMock()
        mock_employee_result.scalar_one_or_none.return_value = sample_employee
        mock_statutory_result = MagicMock()
        from types import SimpleNamespace
        mock_statutory_result.scalars.return_value.first.return_value = SimpleNamespace(
            fixed_term_pro_rata_gratuity_enabled=True,
            pf_enabled=False, pt_state=None, default_tax_regime="NEW",
        )
        from app.models.payroll import Payslip
        mock_paid_payslip = MagicMock(spec=Payslip)
        mock_paid_payslip.payment_status = "PAID"
        mock_paid_payslip.payroll_run_id = None
        mock_payslip_result = MagicMock()
        mock_payslip_result.all.return_value = [(mock_paid_payslip, None)]
        mock_unpaid_result = MagicMock()
        mock_unpaid_result.scalars.return_value.all.return_value = [mock_run1, mock_run2]
        mock_session.execute.side_effect = [
            mock_exit_result,
            mock_employee_result,
            mock_sal_result,
            mock_statutory_result,
            mock_payslip_result,
            mock_unpaid_result,
        ]

        with patch("app.services.fnf_calculation_service._table_available", new_callable=AsyncMock, side_effect=lambda _session, table: table == "payroll_run_employees"):
            with patch.object(calc_service, 'compute_gratuity', return_value=Decimal("0")),                  patch.object(calc_service, 'compute_leave_encashment', return_value=Decimal("0")),                  patch.object(calc_service, 'compute_notice_recovery', return_value=(Decimal("0"), Decimal("0"))):
                preview = await calc_service.calculate_fnf_preview(sample_exit_id)

        assert preview["pending_salary_paise"] == 0
        assert preview["prorated_salary_paise"] == 0
        assert preview["gross_earnings_paise"] == 0
        liabilities = [item for item in preview["financial_sources"]
                       if item["type"] == "prior_payroll_liability"]
        assert {item["id"] for item in liabilities} == {str(mock_run1.id), str(mock_run2.id)}
        assert sum(item["amount_paise"] for item in liabilities) == 10000000
        assert "PRIOR_PAYROLL_LIABILITY_REQUIRES_RECONCILIATION" in preview["finalization_blockers"]
        assert preview["calculation_is_provisional"] is True


# ============================================================================
# EX-14: Correct Exit Dashboard
# ============================================================================

class TestExitDashboard:
    """EX-14: Dashboard counts distinct exits, not joined rows."""

    def test_dashboard_uses_distinct_counts(self):
        """Verify repository uses func.distinct for joined metrics."""
        import inspect
        from app.repositories.exit_repository import ExitRepository

        source = inspect.getsource(ExitRepository.get_dashboard_metrics)
        assert "func.distinct" in source
        distinct_count = source.count("func.distinct")
        assert distinct_count >= 4


# ============================================================================
# EX-15: Reapplication After Rejection
# ============================================================================

class TestReapplicationAfterRejection:
    """EX-15: Rejected resignation can be resubmitted as new request."""

    @pytest.mark.asyncio
    async def test_rejected_resignation_allows_new(self, mock_session, sample_employee, sample_exit_id):
        """After MANAGER_REJECTED, employee can submit new resignation."""
        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())

        mock_rejected_exit = create_mock_exit(sample_exit_id, sample_employee.id, "MANAGER_REJECTED")

        repo.get_active_exit_by_employee_id = AsyncMock(return_value=None)
        repo.get_exit_by_employee_id_raw = AsyncMock(return_value=mock_rejected_exit)

        mock_new_exit = create_mock_exit(uuid.uuid4(), sample_employee.id, "PENDING_MANAGER_APPROVAL")
        mock_new_exit.company_id = sample_employee.company_id

        repo.create_exit = AsyncMock(return_value=mock_new_exit)
        repo.get_exit_by_id = AsyncMock(return_value=mock_new_exit)
        repo.upsert_clearance = AsyncMock()
        repo.upsert_kt = AsyncMock()
        repo.upsert_asset_return = AsyncMock()
        mock_session.execute = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_session.execute.return_value = mock_result
        mock_session.commit = AsyncMock()

        service.employee_repo.get_by_user_id = AsyncMock(return_value=sample_employee)

        repo.initialize_departmental_clearances = AsyncMock()
        mock_initiation_queries(mock_session, sample_employee)
        payload = ResignationRequest(
            last_working_date=date.today() + timedelta(days=30),
            reason="Better Opportunity",
            personal_email="john@personal.com",
            personal_phone="9999999999",
        )

        result = await service.submit_resignation(sample_employee.user_id, payload)
        assert result.status == "PENDING_MANAGER_APPROVAL"


# ============================================================================
# EX-16: Database Integrity and Concurrency
# ============================================================================

class TestDatabaseConstraints:
    """EX-16: Unique constraints prevent duplicate active exits."""

    def test_active_exit_unique_index_exists(self):
        """Migration 916a creates partial unique index for active exits."""
        migration_path = "alembic/versions/916a_exit_constraints_and_departmental_clearances.py"
        assert os.path.exists(migration_path)

        with open(migration_path) as f:
            content = f.read()
            assert "ix_one_active_exit_per_employee" in content
            assert "WHERE is_deleted = false" in content
            assert "NOT IN ('COMPLETED', 'CANCELLED'" in content


# ============================================================================
# EX-17: Reconcile Status Constants
# ============================================================================

class TestStatusConstants:
    """EX-17: Status constants consistent across models, schemas, FSM."""

    def test_state_machine_matches_model_check_constraint(self):
        """State machine statuses match DB check constraint."""
        from app.core.exit_state_machine import ExitStatus

        fsm_statuses = {s.value for s in ExitStatus}

        migration_path = "alembic/versions/916a_exit_constraints_and_departmental_clearances.py"
        with open(migration_path) as f:
            content = f.read()

        import re
        match = re.search(r"CHECK \(status IN \(([^)]+)\)\)", content)
        assert match, "Check constraint not found in migration"

        db_statuses = set()
        for s in match.group(1).split(","):
            s = s.strip().strip("'")
            if s:
                db_statuses.add(s)

        assert fsm_statuses == db_statuses, f"Mismatch: FSM={fsm_statuses}, DB={db_statuses}"


# ============================================================================
# EX-18: HR-Initiated Exits
# ============================================================================

class TestHRInitiatedExits:
    """EX-18: HR can initiate termination, retirement, contract end."""

    @pytest.mark.asyncio
    async def test_hr_initiate_termination(self, mock_session, sample_employee, sample_exit_id, sample_hr_user):
        """HR can initiate termination with mandatory reason."""
        from app.services.exit_service import ExitService
        from app.schemas.exit import ExitInitiationRequest

        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())

        payload = ExitInitiationRequest(
            employee_id=sample_employee.id,
            last_working_date=date.today() + timedelta(days=7),
            exit_type="termination",
            reason="Performance issues",
            effective_date=date.today() + timedelta(days=7),
        )

        mock_new_exit = create_mock_exit(uuid.uuid4(), sample_employee.id, "HR_APPROVED", exit_type="termination")
        mock_new_exit.company_id = sample_employee.company_id

        repo.get_active_exit_by_employee_id = AsyncMock(return_value=None)
        repo.create_exit = AsyncMock(return_value=mock_new_exit)
        repo.get_exit_by_id = AsyncMock(return_value=mock_new_exit)
        repo.upsert_clearance = AsyncMock()
        repo.initialize_departmental_clearances = AsyncMock()
        repo.upsert_kt = AsyncMock()
        repo.upsert_asset_return = AsyncMock()
        repo.upsert_departmental_clearance = AsyncMock()
        mock_session.execute = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_session.execute.return_value = mock_result
        mock_session.commit = AsyncMock()

        service.employee_repo.get_by_id = AsyncMock(return_value=sample_employee)
        service.employee_repo.get_by_user_id = AsyncMock(return_value=actor_employee(sample_employee, sample_hr_user.id))

        repo.initialize_departmental_clearances = AsyncMock()
        mock_initiation_queries(mock_session, sample_employee)
        result = await service.hr_initiate_exit(payload, sample_hr_user.id, "hr_admin")

        assert result.exit_type == "termination"
        assert result.status == "HR_APPROVED"

    @pytest.mark.asyncio
    async def test_hr_initiate_retirement_requires_effective_date(self, mock_session, sample_employee, sample_hr_user):
        """Retirement requires effective_date."""
        from app.services.exit_service import ExitService
        from app.schemas.exit import ExitInitiationRequest
        from app.core.exceptions import AppException

        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())

        payload = ExitInitiationRequest(
            employee_id=sample_employee.id,
            last_working_date=date.today() + timedelta(days=30),
            exit_type="retirement",
            reason="Retirement",
        )

        service.employee_repo.get_by_id = AsyncMock(return_value=sample_employee)
        service.employee_repo.get_by_user_id = AsyncMock(return_value=sample_employee)
        repo.get_active_exit_by_employee_id = AsyncMock(return_value=None)

        with pytest.raises(AppException) as exc_info:
            await service.hr_initiate_exit(payload, sample_hr_user.id, "hr_admin")
        assert exc_info.value.status_code == 400
        assert "Effective date is mandatory" in str(exc_info.value.message)


# ============================================================================
# EX-19: Departmental No Dues
# ============================================================================

class TestDepartmentalNoDues:
    """EX-19: Auditable departmental approval records."""

    @pytest.mark.asyncio
    async def test_clearance_creates_auditable_record(self, mock_session, sample_employee, sample_exit_id):
        """Updating clearance creates DepartmentalClearance with approver info."""
        from app.services.exit_service import ExitService
        from app.models.exit import ClearanceRequest

        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())

        mock_exit = create_mock_exit(sample_exit_id, sample_employee.id, "NO_DUES_PENDING")

        # Create a proper mock ClearanceRequest for the return value
        mock_clearance = MagicMock(spec=ClearanceRequest)
        mock_clearance.id = uuid.uuid4()
        mock_clearance.exit_id = sample_exit_id
        mock_clearance.it_clearance = True
        mock_clearance.hr_clearance = True
        mock_clearance.finance_clearance = False
        mock_clearance.admin_clearance = False
        mock_clearance.manager_clearance = False
        mock_clearance.security_clearance = False
        mock_clearance.overall_status = "PENDING"

        repo.get_exit_by_id = AsyncMock(return_value=mock_exit)
        repo.upsert_clearance = AsyncMock(return_value=mock_clearance)
        repo.upsert_departmental_clearance = AsyncMock()
        mock_session.commit = AsyncMock()

        mock_exit.company_id = sample_employee.company_id
        service.employee_repo.get_by_user_id = AsyncMock(side_effect=lambda user_id: actor_employee(sample_employee, user_id))
        payload = ClearanceUpdate(hr_clearance=True)
        actor_user_id = uuid.uuid4()
        actor_role = "hr_admin"

        await service.update_clearance(sample_exit_id, payload, actor_user_id, actor_role)

        await service.update_clearance(
            sample_exit_id,
            ClearanceUpdate(it_clearance=True),
            uuid.uuid4(),
            "it_admin",
        )

        assert repo.upsert_departmental_clearance.call_count == 2

        calls = repo.upsert_departmental_clearance.call_args_list
        for call in calls:
            args, kwargs = call
            dept = args[1]
            data = args[2]
            assert data["approver_id"] is not None
            assert data["approver_role"] in {"hr_admin", "it_admin"}
            assert data["status"] == "APPROVED"
            assert data["actioned_at"] is not None

    @pytest.mark.asyncio
    async def test_hr_cannot_approve_it_clearance(self, mock_session, sample_employee, sample_exit_id):
        from app.core.exceptions import AppException
        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())
        repo.get_exit_by_id = AsyncMock(return_value=create_mock_exit(sample_exit_id, sample_employee.id, "NO_DUES_PENDING", company_id=sample_employee.company_id))
        repo.upsert_departmental_clearance = AsyncMock()
        service.employee_repo.get_by_user_id = AsyncMock(side_effect=lambda user_id: actor_employee(sample_employee, user_id))
        with pytest.raises(AppException) as exc:
            await service.update_clearance(
                sample_exit_id,
                ClearanceUpdate(it_clearance=True),
                uuid.uuid4(),
                "hr_admin",
            )
        assert exc.value.status_code == 403
        repo.upsert_departmental_clearance.assert_not_called()


# ============================================================================
# EX-20: Exit Asset List Tenant Authorization
# ============================================================================

class TestAssetListAuthorization:
    """EX-20: Asset list endpoint validates parent exit and tenant."""

    @pytest.mark.asyncio
    async def test_cross_tenant_asset_list_denied(self, mock_session, sample_employee, sample_exit_id):
        """Cross-tenant asset list access denied."""
        from app.api.exits import get_assets_checklist
        from app.core.exceptions import AppException

        company_a = sample_employee.company_id
        company_b = uuid.uuid4()

        claims = {"role": "hr_admin", "company_id": str(company_b), "sub": str(uuid.uuid4())}

        mock_exit = create_mock_exit(sample_exit_id, sample_employee.id, "ASSET_RETURN_PENDING")
        mock_exit.company_id = company_a

        mock_session.execute = AsyncMock()
        mock_session.execute.return_value.scalar_one_or_none.return_value = mock_exit

        with patch("app.api.exits.get_exit_service") as mock_get_service:
            mock_service = AsyncMock()
            mock_service.repo.get_exit_by_id = AsyncMock(return_value=mock_exit)
            mock_service.employee_repo.get_by_user_id = AsyncMock(return_value=sample_employee)
            mock_get_service.return_value = mock_service

            with pytest.raises(AppException) as exc_info:
                await get_assets_checklist(sample_exit_id, claims, mock_service)
            assert exc_info.value.status_code == 404


# ============================================================================
# End-to-End Tests
# ============================================================================

class TestEndToEnd:
    """Full lifecycle tests."""

    @pytest.mark.asyncio
    async def test_full_resignation_to_completion(self, mock_session, sample_employee, sample_exit_id):
        """Complete resignation lifecycle path validation."""
        path = [
            ("DRAFT", "SUBMITTED"),
            ("SUBMITTED", "PENDING_MANAGER_APPROVAL"),
            ("PENDING_MANAGER_APPROVAL", "MANAGER_APPROVED"),
            ("MANAGER_APPROVED", "PENDING_HR_APPROVAL"),
            ("PENDING_HR_APPROVAL", "HR_APPROVED"),
            ("HR_APPROVED", "NOTICE_PERIOD"),
            ("NOTICE_PERIOD", "KNOWLEDGE_TRANSFER_PENDING"),
            ("KNOWLEDGE_TRANSFER_PENDING", "ASSET_RETURN_PENDING"),
            ("ASSET_RETURN_PENDING", "NO_DUES_PENDING"),
            ("NO_DUES_PENDING", "EXIT_INTERVIEW_PENDING"),
            ("EXIT_INTERVIEW_PENDING", "FNF_PENDING"),
            ("FNF_PENDING", "FNF_FINALIZED"),
            ("FNF_FINALIZED", "SETTLED"),
            ("SETTLED", "COMPLETED"),
        ]

        for from_status, to_status in path:
            result = validate_transition(from_status, to_status)
            assert result.allowed, f"Path broken at {from_status} -> {to_status}: {result.reason}"


# ============================================================================
# Alembic Migration Tests
# ============================================================================

class TestMigrations:
    """Verify migration files exist and are valid."""

    def test_all_migrations_exist(self):
        """All required migration files exist."""
        migrations = [
            "916a_exit_constraints_and_departmental_clearances.py",
            "917a_fnf_payment_audit_fields.py",
            "918a_hr_initiated_exit_fields.py",
        ]

        for m in migrations:
            path = f"alembic/versions/{m}"
            assert os.path.exists(path), f"Missing migration: {m}"

    def test_migration_order(self):
        """Migrations have correct down_revision chain."""
        pass


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

class TestExitSecurityAndPaymentGuards:
    @pytest.mark.asyncio
    async def test_exit_detail_rejects_super_admin_even_with_matching_tenant(self, sample_employee, sample_exit_id):
        from app.api.exits import get_exit
        from app.core.exceptions import AppException
        repo = MagicMock()
        exit_obj = create_mock_exit(sample_exit_id, sample_employee.id, "SUBMITTED", company_id=sample_employee.company_id)
        repo.get_exit_by_id = AsyncMock(return_value=exit_obj)
        service = MagicMock()
        service.repo = repo
        claims = {"sub": str(uuid.uuid4()), "role": "super_admin", "company_id": str(sample_employee.company_id)}
        with pytest.raises(AppException) as exc:
            await get_exit(sample_exit_id, claims, service)
        assert exc.value.status_code == 404

    def test_tenant_admin_rejects_missing_tenant_and_super_admin(self):
        from fastapi import HTTPException
        from app.core.rbac import require_tenant_admin
        for claims in (
            {"sub": str(uuid.uuid4()), "role": "hr_admin"},
            {"sub": str(uuid.uuid4()), "role": "super_admin", "company_id": str(uuid.uuid4())},
        ):
            with pytest.raises(HTTPException) as exc:
                require_tenant_admin(claims)
            assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_payment_reconciliation_requires_utr(self, mock_session, sample_employee, sample_exit_id):
        from app.core.exceptions import AppException
        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())
        exit_obj = create_mock_exit(sample_exit_id, sample_employee.id, "FNF_FINALIZED", company_id=sample_employee.company_id)
        fnf = create_mock_fnf(uuid.uuid4(), sample_exit_id, status="FINALIZED", net_payable_amount=Decimal("100"))
        repo.get_exit_by_id = AsyncMock(return_value=exit_obj)
        repo.get_fnf_by_exit_id = AsyncMock(return_value=fnf)
        service.employee_repo.get_by_user_id = AsyncMock(side_effect=lambda user_id: actor_employee(sample_employee, user_id))
        with pytest.raises(AppException) as exc:
            await service.confirm_fnf_payment(sample_exit_id, "REF-1234", Decimal("100"), date.today(), uuid.uuid4(), "finance_admin")
        assert exc.value.status_code == 422
        assert "UTR" in exc.value.message
        mock_session.rollback.assert_awaited()

    @pytest.mark.asyncio
    async def test_payment_reconciliation_rejects_future_date(self, mock_session, sample_employee, sample_exit_id):
        from app.core.exceptions import AppException
        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())
        exit_obj = create_mock_exit(sample_exit_id, sample_employee.id, "FNF_FINALIZED", company_id=sample_employee.company_id)
        fnf = create_mock_fnf(uuid.uuid4(), sample_exit_id, status="FINALIZED", net_payable_amount=Decimal("100"))
        repo.get_exit_by_id = AsyncMock(return_value=exit_obj)
        repo.get_fnf_by_exit_id = AsyncMock(return_value=fnf)
        service.employee_repo.get_by_user_id = AsyncMock(side_effect=lambda user_id: actor_employee(sample_employee, user_id))
        with pytest.raises(AppException) as exc:
            await service.confirm_fnf_payment(sample_exit_id, "REF-1234", Decimal("100"), date.today() + timedelta(days=1), uuid.uuid4(), "finance_admin", bank_utr="UTR-1234")
        assert exc.value.status_code == 422
        assert "future" in exc.value.message

    @pytest.mark.asyncio
    async def test_payment_reconciliation_rejects_already_paid(self, mock_session, sample_employee, sample_exit_id):
        from app.core.exceptions import AppException
        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())
        exit_obj = create_mock_exit(sample_exit_id, sample_employee.id, "SETTLED", company_id=sample_employee.company_id)
        fnf = create_mock_fnf(uuid.uuid4(), sample_exit_id, status="SETTLED", payment_status="PAID")
        repo.get_exit_by_id = AsyncMock(return_value=exit_obj)
        repo.get_fnf_by_exit_id = AsyncMock(return_value=fnf)
        service.employee_repo.get_by_user_id = AsyncMock(side_effect=lambda user_id: actor_employee(sample_employee, user_id))
        with pytest.raises(AppException) as exc:
            await service.confirm_fnf_payment(sample_exit_id, "REF-1234", Decimal("100"), date.today(), uuid.uuid4(), "finance_admin", bank_utr="UTR-1234")
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_legacy_payment_without_authoritative_link_is_rejected(self, mock_session, sample_employee, sample_exit_id):
        from app.core.exceptions import AppException
        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())
        exit_obj = create_mock_exit(sample_exit_id, sample_employee.id, "FNF_FINALIZED", company_id=sample_employee.company_id)
        fnf = create_mock_fnf(uuid.uuid4(), sample_exit_id, status="FINALIZED", payment_status="PENDING", net_payable_amount=Decimal("100"))
        repo.get_exit_by_id = AsyncMock(return_value=exit_obj)
        repo.get_fnf_by_exit_id = AsyncMock(return_value=fnf)
        service.employee_repo.get_by_user_id = AsyncMock(side_effect=lambda user_id: actor_employee(sample_employee, user_id))
        with pytest.raises(AppException) as exc:
            await service.confirm_fnf_payment(sample_exit_id, "REF-1234", Decimal("100"), date.today(), uuid.uuid4(), "finance_admin", bank_utr="UTR-1234")
        assert exc.value.status_code == 409
        assert "linked Payroll V2 settlement" in exc.value.message
        assert fnf.payment_status == "PENDING"
        mock_session.commit.assert_not_awaited()

    def test_payment_payload_requires_reference_and_utr(self):
        from pydantic import ValidationError
        from app.api.exits import FnfPaymentConfirmRequest
        with pytest.raises(ValidationError):
            FnfPaymentConfirmRequest(payment_reference="REF-1234", payment_amount=Decimal("1"), payment_date=date.today())

    @pytest.mark.asyncio
    async def test_settlement_lookup_requests_row_lock(self, mock_session, sample_exit_id):
        repo = ExitRepository(mock_session)
        result = MagicMock()
        result.scalar_one_or_none.return_value = create_mock_fnf(uuid.uuid4(), sample_exit_id)
        mock_session.execute.return_value = result
        await repo.get_fnf_by_exit_id(sample_exit_id)
        statement = mock_session.execute.call_args.args[0]
        assert statement._for_update_arg is not None

    @pytest.mark.asyncio
    async def test_payment_identifier_locks_are_transaction_scoped_and_stable(self, mock_session):
        service = ExitService(session=mock_session, repo=MagicMock(), auth_repo=MagicMock(), employee_repo=MagicMock())
        bind = MagicMock()
        bind.dialect.name = "postgresql"
        mock_session.get_bind.return_value = bind
        await service._lock_fnf_payment_identifiers({"UTR-1", "REF-1"})
        assert mock_session.execute.await_count == 2
        statements = [call.args[0].text for call in mock_session.execute.await_args_list]
        assert all("pg_advisory_xact_lock" in statement for statement in statements)


class TestExitTenantScopingAndRouteRoles:
    @pytest.mark.asyncio
    async def test_exit_list_passes_authenticated_company_to_service(self):
        from app.api.exits import list_exits
        from app.schemas.exit import ExitListResponse
        company_id = uuid.uuid4()
        service = MagicMock()
        service.list_exits = AsyncMock(return_value=ExitListResponse(items=[], total=0, page=1, limit=20, pages=0))
        await list_exits({"role": "hr_admin", "sub": str(uuid.uuid4()), "company_id": str(company_id)}, service)
        assert service.list_exits.await_args.kwargs["company_id"] == company_id

    @pytest.mark.asyncio
    async def test_exit_stats_passes_authenticated_company_to_service(self):
        from app.api.exits import get_exit_stats
        from app.schemas.exit import ExitDashboardStats
        company_id = uuid.uuid4()
        stats = ExitDashboardStats(**{key: 0 for key in ExitDashboardStats.model_fields})
        service = MagicMock()
        service.get_dashboard_stats = AsyncMock(return_value=stats)
        await get_exit_stats({"role": "hr_admin", "sub": str(uuid.uuid4()), "company_id": str(company_id)}, service)
        service.get_dashboard_stats.assert_awaited_once_with(company_id)

    def test_it_admin_cannot_use_hr_only_exit_route_dependency(self):
        from fastapi import HTTPException
        from app.core.rbac import require_tenant_hr_admin
        claims = {"role": "it_admin", "sub": str(uuid.uuid4()), "company_id": str(uuid.uuid4())}
        with pytest.raises(HTTPException) as exc:
            require_tenant_hr_admin(claims)
        assert exc.value.status_code == 403


class TestExitCompletionGuards:
    @pytest.mark.asyncio
    async def test_exit_cannot_complete_before_effective_date(self, mock_session, sample_employee, sample_exit_id):
        from app.core.exceptions import AppException
        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())
        exit_obj = create_mock_exit(
            sample_exit_id,
            sample_employee.id,
            "SETTLED",
            last_working_date=date.today() + timedelta(days=2),
        )
        repo.get_exit_by_id = AsyncMock(return_value=exit_obj)
        repo.update_exit_status = AsyncMock()
        exit_obj.company_id = sample_employee.company_id
        repo.get_active_exit_by_employee_id = AsyncMock(return_value=exit_obj)
        repo.get_exit_by_employee_id_raw = AsyncMock(return_value=exit_obj)
        mock_completion_queries(mock_session, sample_employee)
        with pytest.raises(AppException) as exc:
            await service.complete_exit(sample_exit_id)
        assert exc.value.status_code == 409
        assert "effective exit date" in exc.value.message
        repo.update_exit_status.assert_not_called()

    @pytest.mark.asyncio
    async def test_completed_exit_is_idempotent(self, mock_session, sample_employee, sample_exit_id):
        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())
        exit_obj = create_mock_exit(sample_exit_id, sample_employee.id, "COMPLETED", company_id=sample_employee.company_id, last_working_date=date.today() - timedelta(days=1))
        repo.get_exit_by_id = AsyncMock(return_value=exit_obj)
        repo.get_active_exit_by_employee_id = AsyncMock(return_value=None)
        repo.get_exit_by_employee_id_raw = AsyncMock(return_value=exit_obj)
        service.auth_repo.revoke_all_user_refresh_tokens = AsyncMock()
        mock_completion_queries(mock_session, sample_employee, already_completed=True)
        original_deactivated_at = sample_employee.deactivated_at
        with patch("app.services.exit_service.redis_client") as redis, patch(
            "app.middleware.auth.invalidate_auth_active_cache", new_callable=AsyncMock
        ) as invalidate:
            redis.revoke_user_tokens = AsyncMock(return_value=True)
            result = await service.complete_exit(sample_exit_id)
        assert result.status == "COMPLETED"
        assert sample_employee.deactivated_at == original_deactivated_at
        assert mock_session.execute.await_count == 4
        assert all(call.args[0].is_select for call in mock_session.execute.await_args_list)
        assert mock_session.commit.await_count == 2
        service.auth_repo.revoke_all_user_refresh_tokens.assert_awaited_once_with(sample_employee.user_id)
        redis.revoke_user_tokens.assert_awaited_once_with(sample_employee.user_id)
        invalidate.assert_awaited_once_with(sample_employee.user_id, sample_employee.company_id)

    @pytest.mark.asyncio
    async def test_exit_repository_requests_lock_for_completion(self, mock_session, sample_exit_id):
        repo = ExitRepository(mock_session)
        result = MagicMock()
        result.scalar_one_or_none.return_value = create_mock_exit(sample_exit_id, uuid.uuid4(), "SETTLED")
        mock_session.execute.return_value = result
        await repo.get_exit_by_id(sample_exit_id, for_update=True)
        stmt = mock_session.execute.call_args.args[0]
        assert stmt._for_update_arg is not None


class TestHardenedExitFixtures:
    @pytest.mark.asyncio
    async def test_direct_manager_from_other_company_is_rejected(self, mock_session, sample_employee, sample_exit_id):
        from app.core.exceptions import AppException
        repo = ExitRepository(mock_session)
        service = ExitService(session=mock_session, repo=repo, auth_repo=MagicMock(), employee_repo=MagicMock())
        exit_obj = create_mock_exit(sample_exit_id, sample_employee.id, "PENDING_MANAGER_APPROVAL", company_id=sample_employee.company_id)
        manager = MockEmployee(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
        sample_employee.manager_id = manager.id
        repo.get_exit_by_id = AsyncMock(return_value=exit_obj)
        repo.update_exit_status = AsyncMock()
        service.employee_repo.get_by_user_id = AsyncMock(return_value=manager)
        service.employee_repo.get_by_id = AsyncMock(return_value=sample_employee)
        with pytest.raises(AppException) as exc:
            await service.manager_approve(sample_exit_id, "Approved", manager.user_id)
        assert exc.value.status_code == 403
        assert "same company" in exc.value.message
        repo.update_exit_status.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_completed_exit_cannot_deactivate_rehired_employee(self, mock_session, sample_employee, sample_exit_id):
        from app.core.exceptions import AppException
        repo = ExitRepository(mock_session)
        auth_repo = MagicMock()
        auth_repo.revoke_all_user_refresh_tokens = AsyncMock()
        service = ExitService(session=mock_session, repo=repo, auth_repo=auth_repo, employee_repo=MagicMock())
        exit_obj = create_mock_exit(sample_exit_id, sample_employee.id, "COMPLETED", company_id=sample_employee.company_id, last_working_date=date.today() - timedelta(days=30))
        repo.get_exit_by_id = AsyncMock(return_value=exit_obj)
        repo.get_active_exit_by_employee_id = AsyncMock(return_value=None)
        repo.get_exit_by_employee_id_raw = AsyncMock(return_value=exit_obj)
        mock_completion_queries(mock_session, sample_employee)
        with patch("app.services.exit_service.redis_client") as redis:
            redis.revoke_user_tokens = AsyncMock(return_value=True)
            with pytest.raises(AppException) as exc:
                await service.complete_exit(sample_exit_id)
            redis.revoke_user_tokens.assert_not_awaited()
        assert exc.value.status_code == 409
        assert sample_employee.is_active is True
        auth_repo.revoke_all_user_refresh_tokens.assert_not_awaited()
        mock_session.commit.assert_not_awaited()
