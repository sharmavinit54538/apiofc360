"""Exit Management service layer coordinating approvals, clearances, and termination lifecycles."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from fastapi import Depends, HTTPException, status
from sqlalchemy import func, select, text, update as sa_update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.exceptions import AppException, ConflictException, DatabaseException
from app.core.exit_state_machine import (
    ACTIVE_STATUSES,
    ExitStatus,
    is_terminal,
    validate_transition,
)
from app.core.redis_client import redis_client
from app.db.database import get_db_session
from app.models.asset import Asset
from app.models.exit import FnfSettlement
from app.repositories.auth_repository import AuthRepository
from app.repositories.employee_repository import EmployeeRepository
from app.repositories.exit_repository import ExitRepository
from app.schemas.exit import (
    AssetReturnCreate,
    AssetReturnResponse,
    ClearanceResponse,
    ClearanceUpdate,
    ExitDashboardStats,
    ExitDocumentResponse,
    ExitInitiationRequest,
    ExitInterviewCreate,
    ExitInterviewResponse,
    ExitListResponse,
    ExitResponse,
    FnfCreate,
    FnfResponse,
    KTCreate,
    KTResponse,
    ResignationRequest,
)

logger = logging.getLogger(__name__)
INDIA_TIMEZONE = timezone(timedelta(hours=5, minutes=30))

_ASSET_TAG_PATTERN = re.compile(r"^.*\s+\(([^()]+)\)(?:\s+-\s+[^()]+)?$")
_RESOLVED_ASSET_STATUSES = {"RETURNED", "WAIVED"}
_INVOLUNTARY_NO_STANDARD_LETTERS_EXIT_TYPES = {"termination", "probation_failure", "death"}
_RELIEVING_DOC_TYPES = {"RELIEVING_LETTER", "RELIEVING"}
_EXPERIENCE_DOC_TYPES = {"EXPERIENCE_LETTER", "EXPERIENCE"}


class ExitService:
    def __init__(
        self,
        *,
        session: AsyncSession,
        repo: ExitRepository,
        auth_repo: AuthRepository,
        employee_repo: EmployeeRepository,
    ) -> None:
        self.session = session
        self.repo = repo
        self.auth_repo = auth_repo
        self.employee_repo = employee_repo

    @staticmethod
    def _today_ist() -> date:
        return datetime.now(INDIA_TIMEZONE).date()

    @staticmethod
    def _to_ist_date(value: datetime | date) -> date:
        if isinstance(value, datetime):
            if value.tzinfo is not None:
                return value.astimezone(INDIA_TIMEZONE).date()
            return value.date()
        return value

    @staticmethod
    def _normalize_role(role: str | None) -> str:
        return str(role or "").strip().lower()

    @staticmethod
    def _get_loaded_attr(obj, attr_name: str, default=None):
        """Read an ORM attribute safely without triggering an async lazy load."""
        try:
            state = sa_inspect(obj)
        except Exception:
            return getattr(obj, attr_name, default)
        if attr_name in state.unloaded:
            return default
        return state.dict.get(attr_name, default)

    @staticmethod
    def _mark_json_modified(obj, attr_name: str) -> None:
        """Flag JSON/JSONB mutations so SQLAlchemy persists them on commit."""
        try:
            sa_inspect(obj)
        except Exception:
            return
        flag_modified(obj, attr_name)

    @staticmethod
    def _extract_asset_tag(asset_name: str) -> str:
        cleaned = str(asset_name or "").strip()
        match = _ASSET_TAG_PATTERN.match(cleaned)
        if not match:
            raise AppException(message="Invalid asset tag format on asset return request.", status_code=status.HTTP_400_BAD_REQUEST)
        tag = match.group(1).strip()
        if not tag:
            raise AppException(message="Asset tag cannot be empty.", status_code=status.HTTP_400_BAD_REQUEST)
        return tag

    @staticmethod
    def _normalize_doc_type(doc) -> str:
        raw_type = getattr(doc, "document_type", None)
        if raw_type is None:
            raw_type = getattr(doc, "doc_type", None)
        if hasattr(raw_type, "value"):
            raw_type = raw_type.value
        return re.sub(r"[\s-]+", "_", str(raw_type or "").strip().upper())

    @staticmethod
    def _has_persisted_document_file(doc) -> bool:
        file_attrs = [a for a in ("file_path", "file_url", "document_url", "storage_path") if hasattr(doc, a)]
        if not file_attrs:
            return True
        return any(bool(str(getattr(doc, a) or "").strip()) for a in file_attrs)

    async def _resolve_policy_notice_days(self, employee) -> int | None:
        """Read tenant-specific notice policy from the existing Company JSON settings.

        Configuration contract: hr_settings["exit_policy"]["notice_period_days"].
        Missing configuration is intentionally not treated as a 30-day policy.
        """
        from app.models.company import Company

        if employee.company_id is None:
            raise AppException(message="Employee has no company policy context.", status_code=409)
        result = await self.session.execute(
            select(Company.hr_settings).where(Company.id == employee.company_id)
        )
        settings = result.scalar_one_or_none()
        if settings is None:
            return None
        if not isinstance(settings, dict):
            raise AppException(message="Invalid company HR settings.", status_code=409)
        policy = settings.get("exit_policy")
        if policy is None:
            return None
        if not isinstance(policy, dict):
            raise AppException(message="Invalid company exit policy.", status_code=409)
        days = policy.get("notice_period_days")
        if days is None:
            return None
        if isinstance(days, bool) or not isinstance(days, int) or days < 0:
            raise AppException(message="Company notice period must be a non-negative integer.", status_code=409)
        return days

    def _validate_transition(self, current_status: str, new_status: str) -> None:
        """Validate status transition using centralized state machine."""
        result = validate_transition(current_status, new_status)
        if not result.allowed:
            raise AppException(
                message=result.reason or f"Invalid status transition from {current_status} to {new_status}",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

    async def _advance_exit_status(
        self,
        exit_obj,
        target_status: str,
        *,
        actor_user_id: uuid.UUID | None = None,
        **fields,
    ) -> None:
        current = str(exit_obj.status or "").upper()
        target = str(target_status).upper()
        if current == target:
            return
        self._validate_transition(current, target)
        await self.repo.update_exit_status(exit_obj.id, target, actor_user_id=actor_user_id, **fields)
        exit_obj.status = target

    async def _has_existing_departmental_approval(self, exit_obj, department: str) -> bool:
        """Query authoritative DepartmentalClearance rows directly with FOR UPDATE locking."""
        from app.models.exit import DepartmentalClearance

        dept_upper = str(department or "").strip().upper()
        if not dept_upper:
            raise AppException(message="Department is required for clearance verification.", status_code=status.HTTP_400_BAD_REQUEST)

        filters = [
            DepartmentalClearance.exit_id == exit_obj.id,
            func.upper(DepartmentalClearance.department) == dept_upper,
        ]
        if hasattr(DepartmentalClearance, "company_id"):
            filters.append(DepartmentalClearance.company_id == exit_obj.company_id)

        stmt = select(DepartmentalClearance).where(*filters).with_for_update()
        result = await self.session.execute(stmt)
        rows = result.scalars().all()

        if len(rows) > 1:
            raise ConflictException(
                message=f"Duplicate departmental clearance records detected for department '{dept_upper}'."
            )

        if not rows:
            return False

        record = rows[0]
        if getattr(record, "exit_id", None) != exit_obj.id:
            raise AppException(message="Departmental clearance exit identity mismatch.", status_code=status.HTTP_409_CONFLICT)
        if hasattr(record, "company_id") and record.company_id is not None and record.company_id != exit_obj.company_id:
            raise AppException(message="Access denied: departmental clearance tenant mismatch.", status_code=status.HTTP_403_FORBIDDEN)

        return str(getattr(record, "status", "") or "").strip().upper() == "APPROVED"

    async def _sync_departmental_and_legacy_clearance(
        self,
        exit_obj,
        *,
        department: str,
        legacy_field: str,
        approved: bool,
        actor_user_id: uuid.UUID,
        actor_role: str,
        comments: str,
    ):
        """Keep legacy summary and auditable departmental clearance consistent without overwriting historical approvals."""
        already_approved = await self._has_existing_departmental_approval(exit_obj, department)
        if not (approved and already_approved):
            await self.repo.upsert_departmental_clearance(
                exit_obj.id,
                department,
                {
                    "status": "APPROVED" if approved else "PENDING",
                    "approver_id": actor_user_id,
                    "approver_role": actor_role,
                    "actioned_at": datetime.now(timezone.utc),
                    "comments": comments,
                },
            )
        return await self.repo.upsert_clearance(exit_obj.id, {legacy_field: approved})

    async def _verify_manager_authority(self, exit_obj, actor_user_id: uuid.UUID):
        """Verify actor is same-tenant reporting manager or explicitly delegated approver (never self)."""
        manager_employee = await self.employee_repo.get_by_user_id(actor_user_id)
        if not manager_employee:
            raise AppException(message="Manager profile not found.", status_code=status.HTTP_403_FORBIDDEN)

        exit_employee = await self.employee_repo.get_by_id(exit_obj.employee_id)
        if not exit_employee:
            raise AppException(message="Exit employee not found.", status_code=status.HTTP_404_NOT_FOUND)

        if manager_employee.company_id != exit_obj.company_id or exit_employee.company_id != exit_obj.company_id:
            raise AppException(message="Access denied: manager and employee must belong to the same company.", status_code=status.HTTP_403_FORBIDDEN)

        if manager_employee.id == exit_employee.id:
            raise AppException(message="Access denied: managers cannot approve or reject their own exit request.", status_code=status.HTTP_403_FORBIDDEN)

        if exit_employee.manager_id != manager_employee.id:
            is_delegated = False
            role_metadata = getattr(manager_employee, "role_metadata", None)
            if isinstance(role_metadata, dict):
                delegated_ids = role_metadata.get("delegated_approvals")
                if isinstance(delegated_ids, (list, tuple, set)):
                    normalized_ids = {str(item).strip() for item in delegated_ids if item is not None}
                    if str(exit_employee.id) in normalized_ids:
                        is_delegated = True
            if not is_delegated:
                raise AppException(message="Access denied: not your direct report and no delegation found.", status_code=status.HTTP_403_FORBIDDEN)

        return manager_employee, exit_employee

    async def _verify_hr_actor_tenant(
        self,
        exit_obj,
        actor_user_id: uuid.UUID | None,
        *,
        require_actor: bool,
        allow_self: bool = False,
    ):
        """Validate actor belongs to the same tenant and prevent self-approval."""
        if actor_user_id is None:
            if require_actor:
                raise AppException(message="Authenticated HR actor is required for this operation.", status_code=status.HTTP_403_FORBIDDEN)
            return None

        actor_employee = await self.employee_repo.get_by_user_id(actor_user_id)
        if not actor_employee:
            raise AppException(message="Actor employee profile not found.", status_code=status.HTTP_403_FORBIDDEN)
        if actor_employee.company_id != exit_obj.company_id:
            raise AppException(message="Access denied: cross-tenant exit operation is forbidden.", status_code=status.HTTP_403_FORBIDDEN)
        if not allow_self and actor_employee.id == exit_obj.employee_id:
            raise AppException(message="Access denied: actors cannot approve or reject their own exit request.", status_code=status.HTTP_403_FORBIDDEN)
        return actor_employee

    async def _fetch_exit_payroll_settlements(
        self,
        exit_obj,
        *,
        for_update: bool = False,
        read_lock: bool = False,
    ) -> tuple[list, list]:
        """Load Payroll V2 settlements for an exit within the tenant, separating employee mismatches."""
        from app.models.payroll_models import FullAndFinalSettlement

        stmt = select(FullAndFinalSettlement).where(
            FullAndFinalSettlement.exit_id == exit_obj.id,
            FullAndFinalSettlement.company_id == exit_obj.company_id,
        )
        if for_update:
            stmt = stmt.with_for_update(read=read_lock)

        result = await self.session.execute(stmt)
        rows = result.scalars().all()
        matching_rows = [row for row in rows if row.employee_id == exit_obj.employee_id]
        mismatched_rows = [row for row in rows if row.employee_id != exit_obj.employee_id]
        return matching_rows, mismatched_rows

    async def _verify_document_release_eligibility(
        self,
        exit_uuid: uuid.UUID,
        actor_id: uuid.UUID | None = None,
    ):
        """Verify exit, employee, company, and authoritative settled/paid Payroll V2 FnF."""
        exit_obj = await self.repo.get_exit_by_id(exit_uuid)
        if not exit_obj:
            raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

        if actor_id is not None:
            actor_employee = await self.employee_repo.get_by_user_id(actor_id)
            if actor_employee is not None and actor_employee.company_id != exit_obj.company_id:
                raise AppException(message="Access denied: cross-tenant exit document access is forbidden.", status_code=status.HTTP_403_FORBIDDEN)

        exit_employee = await self.employee_repo.get_by_id(exit_obj.employee_id)
        if not exit_employee or exit_employee.company_id != exit_obj.company_id:
            raise AppException(message="Exit employee identity could not be verified for this tenant.", status_code=status.HTTP_409_CONFLICT)

        if exit_obj.status not in {ExitStatus.SETTLED.value, ExitStatus.COMPLETED.value}:
            raise AppException(message="Relieving and experience letters are locked until FnF is SETTLED.", status_code=status.HTTP_409_CONFLICT)

        matching_rows, mismatched_rows = await self._fetch_exit_payroll_settlements(exit_obj)
        if mismatched_rows:
            raise AppException(message="Linked Payroll V2 settlement belongs to a different employee; authorized reconciliation is required.", status_code=status.HTTP_409_CONFLICT)
        if len(matching_rows) > 1:
            raise AppException(message="Multiple Payroll V2 settlements are linked to this exit; authorized reconciliation is required.", status_code=status.HTTP_409_CONFLICT)
        payroll_fnf = matching_rows[0] if matching_rows else None
        if payroll_fnf is None:
            raise AppException(message="No linked Payroll V2 settlement exists for this exit.", status_code=status.HTTP_409_CONFLICT)

        if payroll_fnf.exit_id != exit_uuid or payroll_fnf.company_id != exit_obj.company_id or payroll_fnf.employee_id != exit_obj.employee_id:
            raise AppException(message="Payroll V2 settlement identity does not match this exit.", status_code=status.HTTP_409_CONFLICT)

        legacy_fnf = await self.repo.get_fnf_by_exit_id(exit_uuid)
        if legacy_fnf is not None:
            if legacy_fnf.payroll_settlement_id is None:
                raise AppException(message="Historical legacy FnF lacks a Payroll V2 settlement link; authorized reconciliation is required.", status_code=status.HTTP_409_CONFLICT)
            if legacy_fnf.payroll_settlement_id != payroll_fnf.id:
                raise AppException(message="Exit FnF link does not match the Payroll V2 settlement; authorized reconciliation is required.", status_code=status.HTTP_409_CONFLICT)

        if str(payroll_fnf.status or "").upper() != "SETTLED":
            raise AppException(message=f"FnF settlement must be SETTLED before exit documents can be issued (current: '{payroll_fnf.status}').", status_code=status.HTTP_409_CONFLICT)
        if str(payroll_fnf.payment_status or "").upper() != "PAID":
            raise AppException(message="FnF payment must be reconciled as PAID before exit documents can be issued.", status_code=status.HTTP_409_CONFLICT)

        return exit_obj

    # ------------------------------------------------------------------
    # Dashboard Metrics
    # ------------------------------------------------------------------

    async def get_dashboard_stats(self, company_id: uuid.UUID) -> ExitDashboardStats:
        try:
            metrics = await self.repo.get_dashboard_metrics(company_id=company_id)
            return ExitDashboardStats(**metrics)
        except SQLAlchemyError as exc:
            logger.exception("get_dashboard_stats: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Employee Operations
    # ------------------------------------------------------------------

    async def submit_resignation(self, user_id: uuid.UUID, payload: ResignationRequest) -> ExitResponse:
        """Employee-initiated resignation."""
        return await self._initiate_exit(
            employee_id=None,
            user_id=user_id,
            payload=payload,
            is_hr_initiated=False,
            actor_user_id=user_id,
            actor_role="employee",
        )

    async def hr_initiate_exit(self, payload: ExitInitiationRequest, actor_user_id: uuid.UUID, actor_role: str) -> ExitResponse:
        """HR/Admin-initiated exit (termination, retirement, contract end, etc.)."""
        actor_role_norm = self._normalize_role(actor_role)
        if actor_role_norm == "super_admin" or actor_role_norm not in {"hr_admin"}:
            raise AppException(message="Only HR/Admin can initiate exits on behalf of employees.", status_code=status.HTTP_403_FORBIDDEN)

        if not payload.employee_id:
            raise AppException(message="employee_id is required for HR-initiated exits.", status_code=status.HTTP_400_BAD_REQUEST)

        target_employee = await self.employee_repo.get_by_id(payload.employee_id)
        if not target_employee:
            raise AppException(message="Target employee not found.", status_code=status.HTTP_404_NOT_FOUND)

        actor_employee = await self.employee_repo.get_by_user_id(actor_user_id)
        if not actor_employee:
            raise AppException(message="Actor employee profile not found.", status_code=status.HTTP_404_NOT_FOUND)

        if target_employee.company_id != actor_employee.company_id:
            raise AppException(message="Cannot initiate exit for employee in different company.", status_code=status.HTTP_403_FORBIDDEN)

        exit_type_norm = str(getattr(payload, "exit_type", "") or "").strip().lower()
        if actor_employee.id == target_employee.id and exit_type_norm in {"termination", "layoff", "probation_failure"}:
            raise AppException(message="HR cannot initiate an involuntary exit on their own profile.", status_code=status.HTTP_403_FORBIDDEN)

        existing = await self.repo.get_active_exit_by_employee_id(payload.employee_id)
        if existing:
            raise ConflictException(message="Employee already has an active exit request.")

        return await self._initiate_exit(
            employee_id=payload.employee_id,
            user_id=target_employee.user_id,
            payload=payload,
            is_hr_initiated=True,
            actor_user_id=actor_user_id,
            actor_role=actor_role_norm,
        )

    async def _initiate_exit(
        self,
        employee_id: uuid.UUID | None,
        user_id: uuid.UUID | None,
        payload: ExitInitiationRequest,
        is_hr_initiated: bool,
        actor_user_id: uuid.UUID,
        actor_role: str,
    ) -> ExitResponse:
        actor_role_norm = self._normalize_role(actor_role)
        exit_type_norm = str(getattr(payload, "exit_type", "resignation") or "resignation").strip().lower()
        logger.info("_initiate_exit | hr_initiated=%s | actor=%s | exit_type=%s", is_hr_initiated, actor_user_id, exit_type_norm)
        try:
            if not is_hr_initiated and exit_type_norm != "resignation":
                raise AppException(message="Employees can only submit voluntary resignations.", status_code=status.HTTP_403_FORBIDDEN)

            if employee_id:
                employee = await self.employee_repo.get_by_id(employee_id)
            else:
                employee = await self.employee_repo.get_by_user_id(user_id) if user_id else None

            if not employee:
                raise AppException(message="Employee profile not found.", status_code=status.HTTP_404_NOT_FOUND)

            # Serialize concurrent exit initiations for the same employee
            from app.models.employee import Employee

            lock_res = await self.session.execute(
                select(Employee)
                .where(Employee.id == employee.id, Employee.company_id == employee.company_id)
                .with_for_update()
            )
            locked_employee = lock_res.scalar_one_or_none()
            if locked_employee is not None:
                employee = locked_employee

            if is_hr_initiated:
                if exit_type_norm in {"termination", "layoff", "probation_failure"} and not payload.reason:
                    raise AppException(message=f"Reason is mandatory for {exit_type_norm}.", status_code=status.HTTP_400_BAD_REQUEST)
                if exit_type_norm == "retirement" and not payload.effective_date:
                    raise AppException(message="Effective date is mandatory for retirement.", status_code=status.HTTP_400_BAD_REQUEST)
                if exit_type_norm == "contract_end" and not payload.effective_date:
                    raise AppException(message="Effective date is mandatory for contract end.", status_code=status.HTTP_400_BAD_REQUEST)

                personal_email = payload.personal_email or employee.personal_email
                personal_phone = payload.personal_phone or employee.phone
            else:
                personal_email = payload.personal_email
                personal_phone = payload.personal_phone

            # Check for existing active exit request (non-terminal) under row lock
            existing = await self.repo.get_active_exit_by_employee_id(employee.id)
            if existing:
                raise ConflictException(message="Employee already has an active exit request pending or in progress.")

            # Resolve authoritative notice period without silently defaulting to 30 days
            policy_notice_days = await self._resolve_policy_notice_days(employee)

            requested_notice_days = getattr(payload, "notice_period_days_required", None)
            if requested_notice_days is not None:
                if isinstance(requested_notice_days, bool) or not isinstance(requested_notice_days, int):
                    raise AppException(message="Notice period days must be an integer.", status_code=status.HTTP_400_BAD_REQUEST)
                if requested_notice_days < 0:
                    raise AppException(message="Notice period days cannot be negative.", status_code=status.HTTP_400_BAD_REQUEST)

            requested_notice_waived = bool(getattr(payload, "notice_waived", False))
            requested_notice_buyout = bool(getattr(payload, "notice_buyout", False))

            if is_hr_initiated:
                notice_waived = requested_notice_waived
                if notice_waived:
                    notice_days = 0
                elif requested_notice_days is not None:
                    notice_days = requested_notice_days
                elif policy_notice_days is not None:
                    notice_days = policy_notice_days
                else:
                    raise AppException(
                        message="Notice period policy is not configured for this employee or company.",
                        status_code=status.HTTP_400_BAD_REQUEST,
                    )
            else:
                if requested_notice_waived:
                    raise AppException(message="Employees cannot self-waive their required notice period.", status_code=status.HTTP_403_FORBIDDEN)
                if policy_notice_days is None:
                    raise AppException(
                        message="Notice period policy is not configured for this employee or company.",
                        status_code=status.HTTP_400_BAD_REQUEST,
                    )
                if requested_notice_days is not None and requested_notice_days < policy_notice_days:
                    raise AppException(message="Employees cannot shorten their policy-required notice period.", status_code=status.HTTP_400_BAD_REQUEST)
                notice_waived = False
                notice_days = policy_notice_days

            if is_hr_initiated:
                if exit_type_norm in {"termination", "layoff", "probation_failure", "death"}:
                    initial_status = ExitStatus.HR_APPROVED.value
                else:
                    initial_status = ExitStatus.PENDING_MANAGER_APPROVAL.value
            else:
                initial_status = ExitStatus.PENDING_MANAGER_APPROVAL.value

            exit_kwargs = {
                "employee_id": employee.id,
                "company_id": employee.company_id,
                "last_working_date": payload.last_working_date,
                "reason": payload.reason,
                "comments": payload.comments,
                "personal_email": personal_email,
                "personal_phone": personal_phone,
                "notice_period_days_required": notice_days,
                "notice_waived": notice_waived,
                "notice_buyout": requested_notice_buyout,
                "status": initial_status,
                "exit_type": exit_type_norm,
                "effective_date": payload.effective_date,
                "initiated_by": actor_user_id if is_hr_initiated else None,
                "initiated_by_role": actor_role_norm if is_hr_initiated else None,
            }

            exit_obj = await self.repo.create_exit(**exit_kwargs)

            await self.repo.upsert_clearance(
                exit_obj.id,
                {
                    "it_clearance": False,
                    "hr_clearance": is_hr_initiated,
                    "finance_clearance": False,
                    "admin_clearance": False,
                    "manager_clearance": False,
                    "security_clearance": False,
                },
            )
            await self.repo.initialize_departmental_clearances(exit_obj.id)

            if is_hr_initiated:
                await self.repo.upsert_departmental_clearance(
                    exit_obj.id,
                    "HR",
                    {
                        "status": "APPROVED",
                        "approver_id": actor_user_id,
                        "approver_role": actor_role_norm,
                        "actioned_at": datetime.now(timezone.utc),
                        "comments": f"Auto-approved by HR initiator ({actor_role_norm})",
                    },
                )
                await self.repo.upsert_clearance(exit_obj.id, {"hr_clearance": True})

            await self.repo.upsert_kt(
                exit_obj.id,
                {"projects_handed_over": "Pending Handover Description", "is_completed": False},
            )

            asset_filters = [
                Asset.employee_id == employee.id,
                Asset.status == "assigned",
                Asset.is_deleted == False,  # noqa: E712
            ]
            if hasattr(Asset, "company_id"):
                asset_filters.append(Asset.company_id == employee.company_id)

            assigned_assets_res = await self.session.execute(select(Asset).where(*asset_filters))
            assigned_assets = assigned_assets_res.scalars().all()

            for asset in assigned_assets:
                asset_name = f"{asset.name} ({asset.tag})"
                if asset.category:
                    asset_name += f" - {asset.category.title()}"
                await self.repo.upsert_asset_return(exit_obj.id, asset_name, {"return_status": "PENDING"})

            await self.session.commit()

            full_exit = await self.repo.get_exit_by_id(exit_obj.id)
            return ExitResponse.model_validate(full_exit)

        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except IntegrityError as exc:
            await self.session.rollback()
            logger.exception("_initiate_exit: integrity error", exc_info=exc)
            raise ConflictException(message="Employee already has an active exit request.") from exc
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("_initiate_exit: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_my_request(self, user_id: uuid.UUID) -> ExitResponse:
        try:
            employee = await self.employee_repo.get_by_user_id(user_id)
            if not employee:
                raise AppException(message="Employee profile not found.", status_code=status.HTTP_404_NOT_FOUND)

            exit_obj = await self.repo.get_exit_by_employee_id_raw(employee.id)
            if not exit_obj:
                raise AppException(message="No resignation request found.", status_code=status.HTTP_404_NOT_FOUND)

            if exit_obj.employee_id != employee.id or exit_obj.company_id != employee.company_id:
                raise AppException(message="Access denied for this exit request.", status_code=status.HTTP_403_FORBIDDEN)

            full_exit = await self.repo.get_exit_by_id(exit_obj.id)
            return ExitResponse.model_validate(full_exit)
        except AppException:
            raise
        except SQLAlchemyError as exc:
            logger.exception("get_my_request: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def cancel_my_request(self, user_id: uuid.UUID) -> None:
        logger.info("cancel_my_request | user_id=%s", user_id)
        try:
            employee = await self.employee_repo.get_by_user_id(user_id)
            if not employee:
                raise AppException(message="Employee profile not found.", status_code=status.HTTP_404_NOT_FOUND)

            active_exit = await self.repo.get_active_exit_by_employee_id(employee.id)
            if not active_exit:
                raise AppException(message="No active resignation request found to cancel.", status_code=status.HTTP_404_NOT_FOUND)

            # Lock the exit record before validating and mutating status
            exit_obj = await self.repo.get_exit_by_id(active_exit.id, for_update=True)
            if not exit_obj:
                raise AppException(message="No active resignation request found to cancel.", status_code=status.HTTP_404_NOT_FOUND)

            if exit_obj.employee_id != employee.id or exit_obj.company_id != employee.company_id:
                raise AppException(message="Access denied: cannot cancel another employee's exit request.", status_code=status.HTTP_403_FORBIDDEN)

            # Employees may ONLY cancel their own voluntary employee-initiated resignation
            exit_type_norm = str(getattr(exit_obj, "exit_type", "") or "").strip().lower()
            initiated_by = getattr(exit_obj, "initiated_by", None)
            initiated_by_role = self._normalize_role(getattr(exit_obj, "initiated_by_role", None))
            is_self_resignation = (
                exit_type_norm == "resignation"
                and (initiated_by is None or initiated_by == user_id)
                and initiated_by_role in {"", "employee"}
            )
            if not is_self_resignation:
                raise AppException(message="Employees can only cancel their own employee-initiated resignation.", status_code=status.HTTP_403_FORBIDDEN)

            # Recheck current status under lock and block finalized/settled/terminal exits
            current_status = str(exit_obj.status or "").upper()
            if (
                is_terminal(current_status)
                or current_status in {ExitStatus.FNF_FINALIZED.value, ExitStatus.SETTLED.value, ExitStatus.COMPLETED.value}
                or str(getattr(exit_obj, "fnf_status", "") or "").upper() in {"FINALIZED", "SETTLED", "PAID"}
            ):
                raise AppException(message=f"Cannot cancel exit request in '{current_status}' status.", status_code=status.HTTP_409_CONFLICT)

            await self._advance_exit_status(exit_obj, ExitStatus.CANCELLED.value, actor_user_id=user_id)

            # Restore employee status from NOTICE_PERIOD to ACTIVE if notice had already begun
            if str(getattr(employee, "employment_status", "") or "").upper() == "NOTICE_PERIOD":
                from app.models.employee import Employee

                await self.session.execute(
                    sa_update(Employee)
                    .where(
                        Employee.id == employee.id,
                        Employee.company_id == employee.company_id,
                        Employee.employment_status == "NOTICE_PERIOD",
                    )
                    .values(employment_status="ACTIVE")
                )

            await self.session.commit()

        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("cancel_my_request: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Manager Approvals
    # ------------------------------------------------------------------

    async def manager_approve(self, exit_uuid: uuid.UUID, remarks: str | None, actor_user_id: uuid.UUID) -> ExitResponse:
        logger.info("manager_approve | exit_id=%s | actor=%s", exit_uuid, actor_user_id)
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            await self._verify_manager_authority(exit_obj, actor_user_id)

            current_status = str(exit_obj.status or "").upper()
            target_status = ExitStatus.PENDING_HR_APPROVAL.value
            if is_terminal(current_status):
                raise AppException(message=f"Cannot approve exit request in terminal status '{current_status}'.", status_code=status.HTTP_409_CONFLICT)
            if current_status == target_status:
                raise ConflictException(message="Exit request has already been approved by manager.")

            await self._advance_exit_status(exit_obj, target_status, actor_user_id=actor_user_id, manager_remarks=remarks)

            # Atomically synchronize auditable departmental and legacy manager clearance
            await self._sync_departmental_and_legacy_clearance(
                exit_obj,
                department="MANAGER",
                legacy_field="manager_clearance",
                approved=True,
                actor_user_id=actor_user_id,
                actor_role="manager",
                comments=remarks or "Approved during manager resignation approval",
            )

            await self.session.commit()
            full_exit = await self.repo.get_exit_by_id(exit_uuid)
            return ExitResponse.model_validate(full_exit)
        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except IntegrityError as exc:
            await self.session.rollback()
            logger.exception("manager_approve: integrity error", exc_info=exc)
            raise ConflictException(message="Concurrent manager clearance update conflict detected.") from exc
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("manager_approve: db error", exc_info=exc)
            raise DatabaseException() from exc
        except Exception:
            await self.session.rollback()
            raise

    async def manager_reject(self, exit_uuid: uuid.UUID, remarks: str | None, actor_user_id: uuid.UUID) -> ExitResponse:
        logger.info("manager_reject | exit_id=%s | actor=%s", exit_uuid, actor_user_id)
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            await self._verify_manager_authority(exit_obj, actor_user_id)

            current_status = str(exit_obj.status or "").upper()
            if current_status == ExitStatus.MANAGER_REJECTED.value:
                raise ConflictException(message="Exit request has already been rejected by manager.")
            if is_terminal(current_status):
                raise AppException(message=f"Cannot reject exit request in terminal status '{current_status}'.", status_code=status.HTTP_409_CONFLICT)

            await self._advance_exit_status(exit_obj, ExitStatus.MANAGER_REJECTED.value, actor_user_id=actor_user_id, manager_remarks=remarks)
            await self.session.commit()
            full_exit = await self.repo.get_exit_by_id(exit_uuid)
            return ExitResponse.model_validate(full_exit)
        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("manager_reject: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # HR Approvals & Notice transitions
    # ------------------------------------------------------------------

    async def list_exits(
        self,
        status_filter: str | None,
        search: str | None,
        page: int,
        limit: int,
        company_id: uuid.UUID,
    ) -> ExitListResponse:
        try:
            safe_page = max(1, page)
            safe_limit = max(1, limit)
            offset = (safe_page - 1) * safe_limit
            exits = await self.repo.list_exits(
                status=status_filter,
                search=search,
                limit=safe_limit,
                offset=offset,
                company_id=company_id,
            )
            total = await self.repo.count_exits(status=status_filter, search=search, company_id=company_id)

            items = []
            for e in exits:
                emp = self._get_loaded_attr(e, "employee", None)
                items.append({
                    "id": e.id,
                    "employee_id": e.employee_id,
                    "employee_name": f"{emp.first_name} {emp.last_name}" if emp else "",
                    "employee_code": emp.employee_id if emp else None,
                    "department": emp.department if emp else None,
                    "status": e.status,
                    "last_working_date": e.last_working_date,
                    "reason": e.reason,
                    "created_at": e.created_at,
                })

            pages = math.ceil(total / safe_limit) if safe_limit > 0 else 0
            return ExitListResponse(items=items, total=total, page=safe_page, limit=safe_limit, pages=pages)
        except SQLAlchemyError as exc:
            logger.exception("list_exits: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_exit(self, exit_uuid: uuid.UUID) -> ExitResponse:
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)
            return ExitResponse.model_validate(exit_obj)
        except AppException:
            raise
        except SQLAlchemyError as exc:
            logger.exception("get_exit: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def hr_approve(self, exit_uuid: uuid.UUID, remarks: str | None, actor_user_id: uuid.UUID | None = None) -> ExitResponse:
        logger.info("hr_approve | exit_id=%s | actor=%s", exit_uuid, actor_user_id)
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            await self._verify_hr_actor_tenant(exit_obj, actor_user_id, require_actor=True, allow_self=False)

            current_status = str(exit_obj.status or "").upper()
            target_status = ExitStatus.HR_APPROVED.value
            if is_terminal(current_status):
                raise AppException(message=f"Cannot approve exit request in terminal status '{current_status}'.", status_code=status.HTTP_409_CONFLICT)
            if current_status == target_status:
                raise ConflictException(message="Exit request has already been approved by HR.")

            await self._advance_exit_status(exit_obj, target_status, actor_user_id=actor_user_id, hr_remarks=remarks)

            # Atomically synchronize auditable departmental and legacy HR clearance
            await self._sync_departmental_and_legacy_clearance(
                exit_obj,
                department="HR",
                legacy_field="hr_clearance",
                approved=True,
                actor_user_id=actor_user_id,
                actor_role="hr_admin",
                comments=remarks or "Approved during HR exit approval",
            )

            exit_cutoff = getattr(exit_obj, "effective_date", None) or getattr(exit_obj, "last_working_date", None)
            if exit_cutoff is not None:
                from app.attendance.services.roster_integration_hooks import cleanup_employee_future_rosters

                await cleanup_employee_future_rosters(
                    self.session,
                    company_id=exit_obj.company_id,
                    employee_id=exit_obj.employee_id,
                    cutoff_date=exit_cutoff,
                    reason=remarks or "Approved during HR exit approval",
                    actor_user_id=actor_user_id,
                )

            await self.session.commit()
            full_exit = await self.repo.get_exit_by_id(exit_uuid)
            return ExitResponse.model_validate(full_exit)
        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except IntegrityError as exc:
            await self.session.rollback()
            logger.exception("hr_approve: integrity error", exc_info=exc)
            raise ConflictException(message="Concurrent HR clearance update conflict detected.") from exc
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("hr_approve: db error", exc_info=exc)
            raise DatabaseException() from exc
        except Exception:
            await self.session.rollback()
            raise

    async def hr_reject(self, exit_uuid: uuid.UUID, remarks: str | None, actor_user_id: uuid.UUID | None = None) -> ExitResponse:
        logger.info("hr_reject | exit_id=%s | actor=%s", exit_uuid, actor_user_id)
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            await self._verify_hr_actor_tenant(exit_obj, actor_user_id, require_actor=True, allow_self=False)

            current_status = str(exit_obj.status or "").upper()
            if current_status == ExitStatus.HR_REJECTED.value:
                raise ConflictException(message="Exit request has already been rejected by HR.")
            if is_terminal(current_status):
                raise AppException(message=f"Cannot reject exit request in terminal status '{current_status}'.", status_code=status.HTTP_409_CONFLICT)

            await self._advance_exit_status(exit_obj, ExitStatus.HR_REJECTED.value, actor_user_id=actor_user_id, hr_remarks=remarks)
            await self.session.commit()
            full_exit = await self.repo.get_exit_by_id(exit_uuid)
            return ExitResponse.model_validate(full_exit)
        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("hr_reject: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def start_notice_period(self, exit_uuid: uuid.UUID, actor_user_id: uuid.UUID | None = None) -> ExitResponse:
        logger.info("start_notice_period | exit_id=%s", exit_uuid)
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            await self._verify_hr_actor_tenant(exit_obj, actor_user_id, require_actor=False, allow_self=True)

            current_status = str(exit_obj.status or "").upper()
            if current_status == ExitStatus.NOTICE_PERIOD.value:
                raise ConflictException(message="Exit request is already in notice period.")
            if is_terminal(current_status):
                raise AppException(message=f"Cannot start notice period for exit in terminal status '{current_status}'.", status_code=status.HTTP_409_CONFLICT)

            await self._advance_exit_status(exit_obj, ExitStatus.NOTICE_PERIOD.value, actor_user_id=actor_user_id)

            from app.models.employee import Employee

            await self.session.execute(
                sa_update(Employee)
                .where(
                    Employee.id == exit_obj.employee_id,
                    Employee.company_id == exit_obj.company_id,
                    Employee.employment_status != "EXITED",
                )
                .values(employment_status="NOTICE_PERIOD")
            )

            await self.session.commit()
            full_exit = await self.repo.get_exit_by_id(exit_uuid)
            return ExitResponse.model_validate(full_exit)

        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("start_notice_period: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def adjust_notice_period(
        self,
        exit_uuid: uuid.UUID,
        payload,
        actor_user_id: uuid.UUID,
    ) -> ExitResponse:
        """Adjust notice period (extension, early release, waiver, or buyout) with audit trail (E18)."""
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)
            await self._verify_hr_actor_tenant(exit_obj, actor_user_id, require_actor=True)

            if is_terminal(str(exit_obj.status or "").upper()):
                raise AppException(
                    message=f"Cannot adjust notice period for exit in terminal status '{exit_obj.status}'.",
                    status_code=status.HTTP_409_CONFLICT,
                )

            if payload.revised_last_working_date is not None:
                if exit_obj.resignation_date and payload.revised_last_working_date < exit_obj.resignation_date:
                    raise AppException(
                        message="Revised last working date cannot be before resignation date.",
                        status_code=status.HTTP_400_BAD_REQUEST,
                    )

            orig_lwd = exit_obj.last_working_date
            if payload.revised_last_working_date is not None:
                exit_obj.last_working_date = payload.revised_last_working_date
            if payload.notice_days_served is not None:
                exit_obj.notice_period_days_served = payload.notice_days_served
            if payload.adjustment_type == "WAIVER":
                exit_obj.notice_waived = bool(payload.waiver_approved or True)
            elif payload.adjustment_type == "BUYOUT":
                exit_obj.notice_buyout = bool(payload.buyout_approved or True)

            audit_note = (
                f"[NOTICE_{payload.adjustment_type}] orig_lwd={orig_lwd} "
                f"new_lwd={exit_obj.last_working_date} by={actor_user_id}: {payload.reason}"
            )
            exit_obj.hr_remarks = f"{exit_obj.hr_remarks}\n{audit_note}".strip() if exit_obj.hr_remarks else audit_note

            await self.session.commit()
            full_exit = await self.repo.get_exit_by_id(exit_uuid, company_id=exit_obj.company_id)
            return ExitResponse.model_validate(full_exit)

        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("adjust_notice_period: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Knowledge Transfer, Assets & Clearances
    # ------------------------------------------------------------------

    async def complete_kt(self, exit_uuid: uuid.UUID, payload: KTCreate) -> KTResponse:
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            if is_terminal(str(exit_obj.status or "").upper()):
                raise AppException(message=f"Cannot update knowledge transfer for exit in terminal status '{exit_obj.status}'.", status_code=status.HTTP_409_CONFLICT)

            recipient_id = getattr(payload, "replacement_assigned_id", None) or getattr(payload, "handover_to_employee_id", None)
            if recipient_id is not None:
                if recipient_id == exit_obj.employee_id:
                    raise AppException(
                        message="Exiting employee cannot be assigned as their own knowledge transfer recipient.",
                        status_code=status.HTTP_400_BAD_REQUEST,
                    )
                recipient = await self.employee_repo.get_by_id(recipient_id)
                if (
                    not recipient
                    or getattr(recipient, "is_deleted", False)
                    or recipient.company_id != exit_obj.company_id
                ):
                    raise AppException(
                        message="Knowledge transfer recipient not found in this organization.",
                        status_code=status.HTTP_404_NOT_FOUND,
                    )
                if str(getattr(recipient, "employment_status", "") or "").upper() in {"EXITED", "TERMINATED"}:
                    raise AppException(
                        message="Knowledge transfer recipient must be an active employee.",
                        status_code=status.HTTP_400_BAD_REQUEST,
                    )

            data = payload.model_dump()
            if payload.is_completed and not payload.completion_date:
                data["completion_date"] = self._today_ist()

            kt = await self.repo.upsert_kt(exit_uuid, data)
            if exit_obj.status in {ExitStatus.HR_APPROVED.value, ExitStatus.NOTICE_PERIOD.value, ExitStatus.KNOWLEDGE_TRANSFER_PENDING.value}:
                target_status = (
                    ExitStatus.ASSET_RETURN_PENDING.value
                    if payload.is_completed
                    else ExitStatus.KNOWLEDGE_TRANSFER_PENDING.value
                )
                await self._advance_exit_status(exit_obj, target_status)
            await self.session.commit()
            return KTResponse.model_validate(kt)
        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("complete_kt: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_assets(self, exit_uuid: uuid.UUID) -> list[AssetReturnResponse]:
        try:
            assets = await self.repo.get_asset_returns_by_exit_id(exit_uuid)
            return [AssetReturnResponse.model_validate(a) for a in assets]
        except SQLAlchemyError as exc:
            logger.exception("get_assets: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def return_asset(self, exit_uuid: uuid.UUID, payload: AssetReturnCreate, actor_user_id: uuid.UUID) -> AssetReturnResponse:
        """Update asset return status and atomically sync with canonical Asset Inventory.

        Validates asset tag, ownership, assignment, and tenant identity under row locks.
        Repeated identical valid return requests are idempotent; missing or unvalidated
        inventory assets are rejected without marking the return as RETURNED.
        """
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            if is_terminal(str(exit_obj.status or "").upper()):
                raise AppException(message=f"Cannot update asset returns for exit in terminal status '{exit_obj.status}'.", status_code=status.HTTP_409_CONFLICT)

            actor_employee = await self.employee_repo.get_by_user_id(actor_user_id)
            if actor_employee is not None and actor_employee.company_id != exit_obj.company_id:
                raise AppException(message="Access denied: cross-tenant asset return is forbidden.", status_code=status.HTTP_403_FORBIDDEN)

            exit_employee = await self.employee_repo.get_by_id(exit_obj.employee_id)
            if not exit_employee or exit_employee.company_id != exit_obj.company_id:
                raise AppException(message="Exit employee identity could not be verified for this tenant.", status_code=status.HTTP_409_CONFLICT)

            asset_return = await self.repo.get_asset_return_by_name(exit_uuid, payload.asset_name)
            if not asset_return:
                raise AppException(message="Asset return record not found.", status_code=status.HTTP_404_NOT_FOUND)

            incoming_status = str(payload.return_status or "").strip().upper()
            existing_status = str(getattr(asset_return, "return_status", "") or "").strip().upper()
            today_ist = self._today_ist()

            if payload.return_date and payload.return_date > today_ist:
                raise AppException(message="Asset return date cannot be in the future.", status_code=status.HTTP_422_UNPROCESSABLE_ENTITY)

            # Prevent duplicate returns while keeping identical valid retries idempotent
            if existing_status == "RETURNED":
                if incoming_status != "RETURNED":
                    raise ConflictException(message="Asset has already been returned and cannot be reverted.")
                if payload.return_date is not None and asset_return.return_date != payload.return_date:
                    raise ConflictException(message="Asset has already been returned with a different return date.")
                return AssetReturnResponse.model_validate(asset_return)

            data = payload.model_dump(exclude={"asset_name"})
            data["return_status"] = incoming_status
            if incoming_status == "RETURNED":
                actual_return_date = payload.return_date or today_ist
                data["return_date"] = actual_return_date

                # Strictly validate asset tag and lock canonical inventory asset before any write
                asset_tag = self._extract_asset_tag(payload.asset_name)
                asset_filters = [
                    Asset.tag == asset_tag,
                    Asset.employee_id == exit_obj.employee_id,
                    Asset.status == "assigned",
                    Asset.is_deleted == False,  # noqa: E712
                ]
                if hasattr(Asset, "company_id"):
                    asset_filters.append(Asset.company_id == exit_obj.company_id)

                asset_res = await self.session.execute(select(Asset).where(*asset_filters).with_for_update())
                matched_assets = asset_res.scalars().all()
                if not matched_assets:
                    raise AppException(
                        message=f"Assigned inventory asset with tag '{asset_tag}' could not be validated for this employee and tenant.",
                        status_code=status.HTTP_404_NOT_FOUND,
                    )
                if len(matched_assets) > 1:
                    raise ConflictException(message=f"Multiple assigned inventory assets match tag '{asset_tag}'; manual verification required.")

                asset = matched_assets[0]
                if hasattr(asset, "company_id") and asset.company_id != exit_obj.company_id:
                    raise AppException(message="Asset tenant mismatch.", status_code=status.HTTP_403_FORBIDDEN)
                if asset.employee_id != exit_obj.employee_id:
                    raise AppException(message="Asset is not assigned to the exiting employee.", status_code=status.HTTP_409_CONFLICT)

                if asset.assigned_at is not None:
                    original_assign_date = self._to_ist_date(asset.assigned_at)
                    if actual_return_date < original_assign_date:
                        raise AppException(message="Asset return date cannot precede the original assignment date.", status_code=status.HTTP_400_BAD_REQUEST)
                else:
                    original_assign_date = today_ist

                asset.status = "available"
                asset.employee_id = None
                asset.assigned_at = None

                from app.models.asset.assignment import AssetAssignmentHistory

                history = AssetAssignmentHistory(
                    asset_id=asset.id,
                    employee_name=f"{exit_employee.first_name} {exit_employee.last_name}",
                    department=exit_employee.department,
                    assign_date=original_assign_date,
                    actual_return_date=actual_return_date,
                    notes=f"Returned during exit process by user {actor_user_id}",
                )
                self.session.add(history)

                # Reassign list and flag JSON column as modified so SQLAlchemy persists it
                existing_timeline = list(asset.timeline) if isinstance(asset.timeline, list) else []
                asset.timeline = [
                    *existing_timeline,
                    {
                        "event": "returned_on_exit",
                        "date": actual_return_date.isoformat(),
                        "actor_id": str(actor_user_id),
                        "exit_id": str(exit_uuid),
                        "notes": "Asset returned as part of employee exit process",
                    },
                ]
                self._mark_json_modified(asset, "timeline")

            for k, v in data.items():
                setattr(asset_return, k, v)

            await self.session.flush()

            # Advance exit status from the asset stage ONLY when every required asset return is resolved
            if exit_obj.status in {
                ExitStatus.HR_APPROVED.value,
                ExitStatus.NOTICE_PERIOD.value,
                ExitStatus.KNOWLEDGE_TRANSFER_PENDING.value,
                ExitStatus.ASSET_RETURN_PENDING.value,
            }:
                return_rows = await self.repo.get_asset_returns_by_exit_id(exit_uuid)
                all_resolved = bool(return_rows) and all(
                    str(getattr(item, "return_status", "") or "").strip().upper() in _RESOLVED_ASSET_STATUSES
                    for item in return_rows
                )
                target_status = ExitStatus.NO_DUES_PENDING.value if all_resolved else ExitStatus.ASSET_RETURN_PENDING.value
                await self._advance_exit_status(exit_obj, target_status, actor_user_id=actor_user_id)

            await self.session.commit()
            return AssetReturnResponse.model_validate(asset_return)
        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("return_asset: db error", exc_info=exc)
            raise DatabaseException() from exc
        except Exception:
            await self.session.rollback()
            raise

    async def update_clearance(self, exit_uuid: uuid.UUID, payload: ClearanceUpdate, actor_user_id: uuid.UUID, actor_role: str) -> ClearanceResponse:
        """Update departmental clearance with auditable approval records.

        Each department approval creates/updates a DepartmentalClearance record
        with approver identity, timestamp, comments, and evidence reference.
        Also updates legacy ClearanceRequest summary fields for backward compatibility.
        """
        try:
            actor_role_norm = self._normalize_role(actor_role)
            if actor_role_norm == "super_admin":
                raise AppException(message="Super Admin cannot perform tenant-level exit clearance approvals.", status_code=status.HTTP_403_FORBIDDEN)

            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            if is_terminal(str(exit_obj.status or "").upper()):
                raise AppException(message=f"Cannot update clearances for exit in terminal status '{exit_obj.status}'.", status_code=status.HTTP_409_CONFLICT)

            data = {k: v for k, v in payload.model_dump().items() if v is not None}
            if not data:
                raise AppException(message="At least one clearance field must be provided.", status_code=status.HTTP_400_BAD_REQUEST)

            role_by_field = {
                "it_clearance": {"it_admin"},
                "hr_clearance": {"hr_admin"},
                "finance_clearance": {"executive", "hr_admin", "finance_admin", "payroll_admin"},
                "admin_clearance": {"hr_admin", "executive", "org_owner"},
                "manager_clearance": {"manager"},
                "security_clearance": {"it_admin"},
            }
            dept_mapping = {
                "it_clearance": "IT",
                "hr_clearance": "HR",
                "finance_clearance": "FINANCE",
                "admin_clearance": "ADMIN",
                "manager_clearance": "MANAGER",
                "security_clearance": "SECURITY",
            }

            actor_employee = await self.employee_repo.get_by_user_id(actor_user_id)
            if actor_employee is not None:
                if actor_employee.company_id != exit_obj.company_id:
                    raise AppException(message="Access denied: cross-tenant clearance approval is forbidden.", status_code=status.HTTP_403_FORBIDDEN)
                if actor_employee.id == exit_obj.employee_id:
                    raise AppException(message="Employees cannot approve their own exit clearances.", status_code=status.HTTP_403_FORBIDDEN)
            elif actor_role_norm in {"org_owner", "executive"}:
                from app.models.user import User

                user_res = await self.session.execute(select(User).where(User.id == actor_user_id))
                actor_user = user_res.scalar_one_or_none()
                if actor_user is None:
                    raise AppException(message="Actor user account not found.", status_code=status.HTTP_403_FORBIDDEN)
                if hasattr(actor_user, "company_id") and actor_user.company_id != exit_obj.company_id:
                    raise AppException(message="Access denied: cross-tenant clearance approval is forbidden.", status_code=status.HTTP_403_FORBIDDEN)
            else:
                raise AppException(message="Actor employee profile not found.", status_code=status.HTTP_403_FORBIDDEN)

            for field in data:
                if field not in role_by_field:
                    raise AppException(message=f"Unsupported clearance field '{field}'.", status_code=status.HTTP_400_BAD_REQUEST)
                if actor_role_norm not in role_by_field[field]:
                    allowed = ", ".join(sorted(role_by_field[field]))
                    raise AppException(
                        message=f"Role '{actor_role}' cannot approve {dept_mapping[field]} clearance. Allowed roles: {allowed}.",
                        status_code=status.HTTP_403_FORBIDDEN,
                    )
                if field == "manager_clearance":
                    await self._verify_manager_authority(exit_obj, actor_user_id)

            legacy_data = {}
            for field, value in sorted(data.items(), key=lambda item: dept_mapping[item[0]]):
                if field in dept_mapping and value is not None:
                    dept = dept_mapping[field]
                    already_approved = await self._has_existing_departmental_approval(exit_obj, dept)
                    if not (bool(value) and already_approved):
                        await self.repo.upsert_departmental_clearance(
                            exit_uuid,
                            dept,
                            {
                                "status": "APPROVED" if value else "PENDING",
                                "approver_id": actor_user_id,
                                "approver_role": actor_role_norm,
                                "actioned_at": datetime.now(timezone.utc),
                                "comments": f"{'Approved' if value else 'Pending'} by {actor_role_norm}",
                            },
                        )
                    legacy_data[field] = value

            cl = await self.repo.upsert_clearance(exit_uuid, legacy_data)
            if cl.overall_status == "CLEARED" and exit_obj.status in {
                ExitStatus.HR_APPROVED.value,
                ExitStatus.NOTICE_PERIOD.value,
                ExitStatus.KNOWLEDGE_TRANSFER_PENDING.value,
                ExitStatus.ASSET_RETURN_PENDING.value,
                ExitStatus.NO_DUES_PENDING.value,
                ExitStatus.EXIT_INTERVIEW_PENDING.value,
            }:
                await self._advance_exit_status(exit_obj, ExitStatus.FNF_PENDING.value, actor_user_id=actor_user_id)
            await self.session.commit()
            return ClearanceResponse.model_validate(cl)
        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except IntegrityError as exc:
            await self.session.rollback()
            logger.exception("update_clearance: integrity error", exc_info=exc)
            raise ConflictException(message="Concurrent clearance update conflict detected.") from exc
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_clearance: db error", exc_info=exc)
            raise DatabaseException() from exc
        except Exception:
            await self.session.rollback()
            raise

    # ------------------------------------------------------------------
    # Exit Interview & FNF
    # ------------------------------------------------------------------

    async def submit_exit_interview(
        self,
        exit_uuid: uuid.UUID,
        payload: ExitInterviewCreate,
        actor_user_id: uuid.UUID | None = None,
    ) -> ExitInterviewResponse:
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)
            if actor_user_id is not None:
                await self._verify_hr_actor_tenant(exit_obj, actor_user_id, require_actor=True)

            if is_terminal(str(exit_obj.status or "").upper()):
                raise AppException(message=f"Cannot submit exit interview for exit in terminal status '{exit_obj.status}'.", status_code=status.HTTP_409_CONFLICT)

            interview = await self.repo.upsert_exit_interview(exit_uuid, payload.model_dump())
            await self.session.commit()
            return ExitInterviewResponse.model_validate(interview)
        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("submit_exit_interview: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_fnf_preview(self, exit_uuid: uuid.UUID) -> dict:
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            if str(exit_obj.status or "").upper() in {
                ExitStatus.CANCELLED.value,
                ExitStatus.MANAGER_REJECTED.value,
                ExitStatus.HR_REJECTED.value,
            }:
                raise AppException(message=f"FnF preview is unavailable for exit in '{exit_obj.status}' status.", status_code=status.HTTP_409_CONFLICT)

            from app.services.fnf_calculation_service import FnfCalculationService

            fnf_calc = FnfCalculationService(self.session)
            # A preview is provisional. Only the authoritative payroll FnF
            # service may finalize after reconciliation; never settle from preview.
            return await fnf_calc.calculate_fnf_preview(exit_uuid)
        except AppException:
            raise
        except Exception as exc:
            logger.exception("get_fnf_preview error", exc_info=exc)
            raise AppException(message="Failed to calculate FNF preview.", status_code=status.HTTP_400_BAD_REQUEST) from exc

    @staticmethod
    def _sync_legacy_fnf_projection(legacy_fnf: FnfSettlement, payroll_fnf) -> None:
        """Copy display fields from Payroll V2; never calculate or pay here."""
        breakup = payroll_fnf.settlement_breakup if isinstance(payroll_fnf.settlement_breakup, dict) else {}

        from app.services.payroll.legacy_projection_values import amounts
        projected = amounts(breakup)
        legacy_fnf.payroll_settlement_id = payroll_fnf.id
        for field, value in projected.items():
            setattr(legacy_fnf, field, value)
        legacy_fnf.net_payable_amount = Decimal(int(payroll_fnf.net_payable_paise or 0)) / Decimal("100")
        legacy_fnf.payment_status = "PAID" if str(payroll_fnf.payment_status or "").upper() == "PAID" else "PENDING"
        legacy_fnf.payment_date = payroll_fnf.payment_date
        legacy_fnf.status = payroll_fnf.status
        legacy_fnf.payment_reference = payroll_fnf.payment_reference
        legacy_fnf.payment_utr = payroll_fnf.payment_utr
        legacy_fnf.payment_confirmed_by = payroll_fnf.payment_confirmed_by
        legacy_fnf.payment_confirmed_at = payroll_fnf.payment_confirmed_at
        if getattr(payroll_fnf, "payment_evidence", None) is not None:
            legacy_fnf.payment_remarks = payroll_fnf.payment_evidence
        legacy_fnf.statement_path = payroll_fnf.statement_path
        legacy_fnf.statement_hash = payroll_fnf.settlement_sheet_hash
        legacy_fnf.settlement_breakup = breakup
        legacy_fnf.settled_at = payroll_fnf.settled_at
        legacy_fnf.generated_letters_json = payroll_fnf.generated_letters_json

    async def _lock_fnf_payment_identifiers(self, identifiers: set[str]) -> None:
        """Serialize payment-reference/UTR checks across settlements on PostgreSQL."""
        bind = self.session.get_bind()
        dialect = getattr(getattr(bind, "dialect", None), "name", None)
        if dialect != "postgresql":
            return
        lock_ids = {
            int.from_bytes(hashlib.sha256(("exit-fnf-payment:" + value).encode("utf-8")).digest()[:8], "big", signed=True)
            for value in identifiers
            if value
        }
        # Deterministic lock order prevents deadlocks when ref and UTR cross-match.
        for lock_id in sorted(lock_ids):
            await self.session.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})

    async def _confirm_fnf_payment_legacy_disabled(
        self,
        exit_uuid: uuid.UUID,
        payment_reference: str,
        payment_amount: Decimal,
        payment_date: date,
        actor_user_id: uuid.UUID,
        actor_role: str,
        bank_utr: str | None = None,
        remarks: str | None = None,
    ) -> FnfResponse:
        """Reject the retired standalone legacy payment path."""
        raise AppException(
            message="Standalone legacy FnF payment reconciliation is disabled; use the linked Payroll V2 settlement.",
            status_code=status.HTTP_409_CONFLICT,
        )

    async def confirm_fnf_payment(
        self,
        exit_uuid: uuid.UUID,
        payment_reference: str,
        payment_amount: Decimal,
        payment_date: date,
        actor_user_id: uuid.UUID,
        actor_role: str,
        bank_utr: str | None = None,
        remarks: str | None = None,
    ) -> FnfResponse:
        """Reconcile payment against the linked authoritative Payroll V2 record."""
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            if str(exit_obj.status or "").upper() in {
                ExitStatus.CANCELLED.value,
                ExitStatus.MANAGER_REJECTED.value,
                ExitStatus.HR_REJECTED.value,
            }:
                raise AppException(message=f"Cannot reconcile FnF payment for exit in '{exit_obj.status}' status.", status_code=status.HTTP_409_CONFLICT)

            actor_role_norm = self._normalize_role(actor_role)
            allowed_roles = {"org_owner", "finance_admin", "hr_admin", "payroll_admin", "executive", "admin"}
            if actor_role_norm == "super_admin" or actor_role_norm not in allowed_roles:
                raise AppException(message="Only authorized Finance or Payroll approvers can reconcile FnF payments.", status_code=status.HTTP_403_FORBIDDEN)

            actor_employee = await self.employee_repo.get_by_user_id(actor_user_id)
            if actor_employee is not None:
                if actor_employee.company_id != exit_obj.company_id:
                    raise AppException(message="Cross-tenant FnF payment reconciliation is forbidden.", status_code=status.HTTP_403_FORBIDDEN)
                if actor_employee.id == exit_obj.employee_id:
                    raise AppException(message="Employees cannot reconcile their own FnF payment.", status_code=status.HTTP_403_FORBIDDEN)

            clean_ref = str(payment_reference or "").strip()
            clean_utr = str(bank_utr or "").strip()
            if len(clean_ref) < 4 or len(clean_utr) < 4:
                raise AppException(message="Payment reference and bank UTR are required for reconciliation.", status_code=status.HTTP_422_UNPROCESSABLE_ENTITY)
            if payment_amount < Decimal("0"):
                raise AppException(message="Payment amount cannot be negative.", status_code=status.HTTP_422_UNPROCESSABLE_ENTITY)
            if payment_date > self._today_ist():
                raise AppException(message="Payment date cannot be in the future.", status_code=status.HTTP_422_UNPROCESSABLE_ENTITY)

            await self._lock_fnf_payment_identifiers({clean_ref, clean_utr})

            legacy_fnf = await self.repo.get_fnf_by_exit_id(exit_uuid)
            if legacy_fnf is not None and str(legacy_fnf.payment_status or "").upper() == "PAID":
                raise AppException(message="Payment already reconciled for this settlement.", status_code=status.HTTP_409_CONFLICT)
            if legacy_fnf is None or legacy_fnf.payroll_settlement_id is None:
                raise AppException(message="No linked Payroll V2 settlement exists for this exit.", status_code=status.HTTP_409_CONFLICT)

            matching_rows, mismatched_rows = await self._fetch_exit_payroll_settlements(exit_obj, for_update=True)
            if mismatched_rows:
                raise AppException(message="Payroll V2 settlement belongs to a different employee; authorized reconciliation is required.", status_code=status.HTTP_409_CONFLICT)
            if len(matching_rows) > 1:
                raise AppException(message="Multiple Payroll V2 settlements are linked to this exit; authorized reconciliation is required.", status_code=status.HTTP_409_CONFLICT)
            payroll_fnf = matching_rows[0] if matching_rows else None
            if payroll_fnf is None:
                raise AppException(message="Linked Payroll V2 settlement was not found for this employee and tenant.", status_code=status.HTTP_409_CONFLICT)
            if payroll_fnf.id != legacy_fnf.payroll_settlement_id:
                raise AppException(message="Exit FnF link does not match the authoritative Payroll V2 settlement; authorized reconciliation is required.", status_code=status.HTTP_409_CONFLICT)
            if payroll_fnf.exit_id != exit_uuid or payroll_fnf.company_id != exit_obj.company_id or payroll_fnf.employee_id != exit_obj.employee_id:
                raise AppException(message="Payroll V2 settlement identity does not match this exit.", status_code=status.HTTP_409_CONFLICT)
            if str(payroll_fnf.payment_status or "").upper() == "PAID":
                raise AppException(message="Payment already reconciled for this settlement.", status_code=status.HTTP_409_CONFLICT)

            from app.services.payroll.full_and_final_service import FullAndFinalService
            from app.services.payroll.money import rupees_to_paise

            payroll_fnf = await FullAndFinalService.confirm_payment(
                session=self.session,
                fnf_id=payroll_fnf.id,
                payment_reference=clean_ref,
                amount_paise=rupees_to_paise(payment_amount),
                payment_date_val=payment_date,
                bank_utr=clean_utr,
                evidence_notes=remarks,
                idempotency_key=f"exit-fnf:{exit_uuid}:{clean_utr}",
                user_id=actor_user_id,
                user_role=actor_role_norm,
                company_id=exit_obj.company_id,
                commit=False,
            )
            self._sync_legacy_fnf_projection(legacy_fnf, payroll_fnf)
            exit_obj.fnf_status = payroll_fnf.payment_status
            await self.session.commit()
            return FnfResponse.model_validate(legacy_fnf)
        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("confirm_fnf_payment: db error", exc_info=exc)
            raise DatabaseException() from exc
        except HTTPException as exc:
            await self.session.rollback()
            raise AppException(message=str(exc.detail), status_code=exc.status_code) from exc
        except Exception:
            await self.session.rollback()
            raise

    async def reconcile_fnf_ledgers(
        self,
        exit_uuid: uuid.UUID,
        prefer_legacy: bool | None = None,
        actor_user_id: uuid.UUID | None = None,
    ) -> dict:
        """Inspect legacy and Payroll V2 FnF ledgers without changing money.

        Historical mismatches require an authorized, evidence-backed resolution;
        this method deliberately never selects a winner, creates a shadow
        settlement, or overwrites either ledger.
        """
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            if actor_user_id is not None:
                actor_employee = await self.employee_repo.get_by_user_id(actor_user_id)
                if actor_employee is not None and actor_employee.company_id != exit_obj.company_id:
                    raise AppException(message="Cross-tenant FnF ledger reconciliation inspection is forbidden.", status_code=status.HTTP_403_FORBIDDEN)

            legacy_fnf = await self.repo.get_fnf_by_exit_id(exit_uuid)
            matching_rows, mismatched_rows = await self._fetch_exit_payroll_settlements(
                exit_obj, for_update=True, read_lock=True
            )
            v2_fnf = matching_rows[0] if len(matching_rows) == 1 else None

            conflicts: list[str] = []
            if mismatched_rows:
                conflicts.append("payroll_settlement_employee_mismatch")
            if len(matching_rows) > 1:
                conflicts.append("multiple_payroll_settlements_for_exit")
            if legacy_fnf is not None and v2_fnf is None:
                conflicts.append("legacy_settlement_has_no_payroll_link")
            if legacy_fnf is None and v2_fnf is not None:
                conflicts.append("payroll_settlement_has_no_legacy_projection")
            if legacy_fnf is not None and v2_fnf is not None:
                if legacy_fnf.payroll_settlement_id != v2_fnf.id:
                    conflicts.append("settlement_link_mismatch")
                legacy_paise = int(
                    (Decimal(str(legacy_fnf.net_payable_amount or 0)) * Decimal("100")).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                )
                if legacy_paise != int(v2_fnf.net_payable_paise or 0):
                    conflicts.append("payable_amount_mismatch")
                legacy_paid = str(legacy_fnf.payment_status or "").upper() == "PAID"
                payroll_paid = str(v2_fnf.payment_status or "").upper() == "PAID"
                if legacy_paid != payroll_paid:
                    conflicts.append("payment_status_mismatch")
            return {
                "exit_id": str(exit_uuid),
                "actions": [],
                "legacy_id": str(legacy_fnf.id) if legacy_fnf else None,
                "v2_id": str(v2_fnf.id) if v2_fnf else None,
                "reconciled": not conflicts,
                "needs_review": bool(conflicts),
                "conflicts": conflicts,
            }
        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("reconcile_fnf_ledgers: db error", exc_info=exc)
            raise DatabaseException() from exc
        except Exception as exc:
            await self.session.rollback()
            logger.exception("reconcile_fnf_ledgers error", exc_info=exc)
            raise AppException(message="Failed to inspect FNF ledger reconciliation state.", status_code=status.HTTP_400_BAD_REQUEST) from exc

    async def submit_fnf(
        self,
        exit_uuid: uuid.UUID,
        payload: FnfCreate,
        *,
        actor_user_id: uuid.UUID | None = None,
        actor_role: str | None = None,
        actor_company_id: uuid.UUID | None = None,
    ) -> FnfResponse:
        try:
            if (
                not isinstance(actor_user_id, uuid.UUID)
                or not actor_user_id.int
                or not isinstance(actor_company_id, uuid.UUID)
                or not actor_company_id.int
                or not actor_role
                or self._normalize_role(actor_role) in {"super_admin", "superadmin", "platform_admin", "root", "super_administrator"}
            ):
                raise AppException(message="Authenticated tenant financial actor required.", status_code=status.HTTP_403_FORBIDDEN)
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            if exit_obj.company_id != actor_company_id or exit_obj.is_deleted:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            # Trusted internal callers must supply the authenticated tenant context.
            # The API boundary independently enforces PAYROLL_FNF_MANAGE.
            actor_employee = await self.employee_repo.get_by_user_id(actor_user_id)
            if actor_employee is not None:
                if (
                    actor_employee.company_id != actor_company_id
                    or actor_employee.user_id != actor_user_id
                    or actor_employee.is_deleted
                    or actor_employee.id == exit_obj.employee_id
                ):
                    raise AppException(message="Cannot submit FnF for your own profile or another organization.", status_code=status.HTTP_403_FORBIDDEN)

            eligible_statuses = {
                ExitStatus.HR_APPROVED.value,
                ExitStatus.NOTICE_PERIOD.value,
                ExitStatus.KNOWLEDGE_TRANSFER_PENDING.value,
                ExitStatus.ASSET_RETURN_PENDING.value,
                ExitStatus.NO_DUES_PENDING.value,
                ExitStatus.EXIT_INTERVIEW_PENDING.value,
                ExitStatus.FNF_PENDING.value,
                ExitStatus.FNF_FINALIZED.value,
                ExitStatus.SETTLED.value,
                ExitStatus.COMPLETED.value,
            }
            if exit_obj.status not in eligible_statuses:
                raise AppException(message="FnF can be submitted only after HR approval.", status_code=status.HTTP_409_CONFLICT)

            exit_employee = await self.employee_repo.get_by_id(exit_obj.employee_id)
            if not exit_employee or exit_employee.company_id != exit_obj.company_id:
                raise AppException(message="Exit employee identity could not be verified for this tenant.", status_code=status.HTTP_409_CONFLICT)

            existing_fnf = await self.repo.get_fnf_by_exit_id(exit_uuid)
            if existing_fnf is not None and existing_fnf.payroll_settlement_id is None:
                raise AppException(
                    message="A historical legacy FnF exists without a Payroll V2 link; authorized reconciliation is required before continuing.",
                    status_code=status.HTTP_409_CONFLICT,
                )

            matching_rows, mismatched_rows = await self._fetch_exit_payroll_settlements(exit_obj, for_update=True)
            if mismatched_rows:
                raise AppException(
                    message="Conflicting Payroll V2 settlement exists for a different employee; authorized reconciliation is required.",
                    status_code=status.HTTP_409_CONFLICT,
                )
            if len(matching_rows) > 1:
                raise AppException(
                    message="Multiple Payroll V2 settlements exist for this exit; authorized reconciliation is required.",
                    status_code=status.HTTP_409_CONFLICT,
                )
            payroll_fnf = matching_rows[0] if matching_rows else None

            if payroll_fnf is None:
                if existing_fnf is not None:
                    raise AppException(
                        message="Legacy FnF and Payroll V2 records conflict; an authorized reconciliation is required.",
                        status_code=status.HTTP_409_CONFLICT,
                    )
                from app.schemas.payroll_v2.full_and_final import ExitDetails
                from app.services.payroll.full_and_final_service import FullAndFinalService

                exit_details = ExitDetails(
                    resignationDate=self._to_ist_date(exit_obj.created_at),
                    lastWorkingDate=exit_obj.last_working_date,
                    exitType=exit_obj.exit_type,
                    reason=exit_obj.reason,
                    noticePeriodDaysRequired=exit_obj.notice_period_days_required or 0,
                    noticePeriodDaysServed=exit_obj.notice_period_days_served or 0,
                    shortfallDays=exit_obj.notice_shortfall_days or 0,
                )
                payroll_fnf = await FullAndFinalService.create_settlement(
                    session=self.session,
                    employee_id=exit_obj.employee_id,
                    exit_details=exit_details,
                    remarks="Created from Exit Management using the authoritative Payroll V2 calculator.",
                    company_id=exit_obj.company_id,
                    user_id=actor_user_id,
                    user_role=actor_role,
                    exit_id=exit_uuid,
                    initial_status="CALCULATED",
                    commit=False,
                )
                if payroll_fnf.company_id != exit_obj.company_id or payroll_fnf.employee_id != exit_obj.employee_id:
                    raise AppException(message="Created Payroll V2 settlement identity mismatch.", status_code=status.HTTP_409_CONFLICT)
            elif existing_fnf is not None and existing_fnf.payroll_settlement_id != payroll_fnf.id:
                raise AppException(
                    message="Exit FnF link does not match the Payroll V2 settlement; authorized reconciliation is required.",
                    status_code=status.HTTP_409_CONFLICT,
                )

            if payroll_fnf is not None and str(payroll_fnf.status or "").upper() in {
                "UNDER_REVIEW",
                "APPROVED",
                "FINALIZED",
                "PAYMENT_INITIATED",
                "PAID",
                "SETTLED",
            }:
                raise AppException(
                    message=f"Cannot modify FnF in '{payroll_fnf.status}' status.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            if existing_fnf is None:
                existing_fnf = FnfSettlement(id=uuid.uuid4(), exit_id=exit_uuid)
                self.session.add(existing_fnf)

            self._sync_legacy_fnf_projection(existing_fnf, payroll_fnf)
            exit_obj.notice_period_days_required = payroll_fnf.notice_period_days_required
            exit_obj.notice_period_days_served = payroll_fnf.notice_period_days_served
            exit_obj.notice_shortfall_days = payroll_fnf.shortfall_days
            if exit_obj.status in {
                ExitStatus.HR_APPROVED.value,
                ExitStatus.NOTICE_PERIOD.value,
                ExitStatus.KNOWLEDGE_TRANSFER_PENDING.value,
                ExitStatus.ASSET_RETURN_PENDING.value,
                ExitStatus.NO_DUES_PENDING.value,
                ExitStatus.EXIT_INTERVIEW_PENDING.value,
            }:
                await self._advance_exit_status(exit_obj, ExitStatus.FNF_PENDING.value)
            exit_obj.fnf_status = payroll_fnf.status
            await self.session.commit()
            return FnfResponse.model_validate(existing_fnf)
        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except IntegrityError as exc:
            await self.session.rollback()
            logger.exception("submit_fnf: integrity error", exc_info=exc)
            raise ConflictException(message="Concurrent FnF settlement conflict detected; verify the existing Payroll V2 settlement.") from exc
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("submit_fnf: db error", exc_info=exc)
            raise DatabaseException() from exc
        except HTTPException as exc:
            await self.session.rollback()
            raise AppException(message=str(exc.detail), status_code=exc.status_code) from exc
        except Exception:
            await self.session.rollback()
            raise

    # ------------------------------------------------------------------
    # Document Generations
    # ------------------------------------------------------------------

    async def get_documents(self, exit_uuid: uuid.UUID) -> list[ExitDocumentResponse]:
        """Return persisted exit documents only after authoritative settlement and payment release checks."""
        try:
            await self._verify_document_release_eligibility(exit_uuid)
            docs = await self.repo.get_documents_by_exit_id(exit_uuid)
            valid_docs = [doc for doc in docs if self._has_persisted_document_file(doc)]
            return [ExitDocumentResponse.model_validate(d) for d in valid_docs]
        except (AppException, ConflictException):
            raise
        except SQLAlchemyError as exc:
            logger.exception("get_documents: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def generate_exit_documents(
        self, exit_uuid: uuid.UUID, actor_id: uuid.UUID | None = None,
    ) -> list[ExitDocumentResponse]:
        """Return real PDF exit letters, unlocked only by a settled and reconciled FnF.

        Reads the authoritative Payroll V2 FullAndFinalSettlement linked to this
        exit to verify settlement, payment, employee, and tenant identity, then
        returns actual persisted documents after verifying required relieving and
        experience letters per exit policy. Never creates placeholder files,
        initiates another settlement, or triggers a payment.
        """
        logger.info("generate_exit_documents | exit_id=%s", exit_uuid)
        try:
            exit_obj = await self._verify_document_release_eligibility(exit_uuid, actor_id=actor_id)

            documents = await self.repo.get_documents_by_exit_id(exit_uuid)
            persisted_documents = [doc for doc in documents if self._has_persisted_document_file(doc)]
            if not persisted_documents:
                raise AppException(message="Settled exit documents were not found.", status_code=status.HTTP_404_NOT_FOUND)

            exit_type_norm = str(getattr(exit_obj, "exit_type", "") or "").strip().lower()
            if exit_type_norm not in _INVOLUNTARY_NO_STANDARD_LETTERS_EXIT_TYPES:
                present_types = {self._normalize_doc_type(doc) for doc in persisted_documents}
                missing_required: list[str] = []
                if not (present_types & _RELIEVING_DOC_TYPES):
                    missing_required.append("RELIEVING_LETTER")
                if not (present_types & _EXPERIENCE_DOC_TYPES):
                    missing_required.append("EXPERIENCE_LETTER")
                if missing_required:
                    raise AppException(
                        message=f"Required settled exit documents are missing: {', '.join(missing_required)}.",
                        status_code=status.HTTP_404_NOT_FOUND,
                    )

            return [ExitDocumentResponse.model_validate(document) for document in persisted_documents]
        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("generate_exit_documents: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # FNF Final Completion & Account Deactivation
    # ------------------------------------------------------------------

    async def complete_exit(self, exit_uuid: uuid.UUID, actor_user_id: uuid.UUID | None = None) -> ExitResponse:
        logger.info("complete_exit | exit_id=%s", exit_uuid)
        try:
            # 1. Unlocked discovery read to determine tenant and employee identity
            exit_stub = await self.repo.get_exit_by_id(exit_uuid)
            if not exit_stub:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            if actor_user_id is not None:
                actor_employee = await self.employee_repo.get_by_user_id(actor_user_id)
                if actor_employee is not None and actor_employee.company_id != exit_stub.company_id:
                    raise AppException(message="Cross-tenant exit completion is forbidden.", status_code=status.HTTP_403_FORBIDDEN)

            from app.models.audit_log import create_audit_entry
            from app.models.employee import Employee
            from app.models.manager import Manager
            from app.models.user import User

            # 2. Consistent lock hierarchy (Employee -> User -> EmployeeExit) to prevent deadlocks
            emp_res = await self.session.execute(
                select(Employee)
                .where(Employee.id == exit_stub.employee_id, Employee.company_id == exit_stub.company_id, Employee.is_deleted.is_(False))
                .with_for_update().execution_options(populate_existing=True)
            )
            employee = emp_res.scalar_one_or_none()
            if employee is None:
                raise AppException(message="Employee profile not found for this tenant.", status_code=status.HTTP_404_NOT_FOUND)

            employee_user_id = getattr(employee, "user_id", None)
            employee_company_id = employee.company_id

            user_obj = None
            if employee_user_id is not None:
                user_res = await self.session.execute(select(User).where(User.id == employee_user_id).with_for_update().execution_options(populate_existing=True))
                user_obj = user_res.scalar_one_or_none()
                if user_obj is None or user_obj.company_id != employee_company_id:
                    raise AppException(message="Employee user identity or tenant mismatch.", status_code=409)

            # Expire unlocked stub before acquiring row lock on EmployeeExit so identity map cannot serve stale state
            try:
                sa_inspect(exit_stub)
                self.session.expire(exit_stub)
            except Exception:
                pass

            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)
            if exit_obj.employee_id != employee.id or exit_obj.company_id != employee.company_id:
                raise AppException(message="Exit employee identity mismatch.", status_code=status.HTTP_409_CONFLICT)

            completed_before = str(exit_obj.status or "").upper() == ExitStatus.COMPLETED.value
            effective_exit_date = exit_obj.effective_date or exit_obj.last_working_date

            # Revalidate employment lifecycle indicators under locks
            active_exit = await self.repo.get_active_exit_by_employee_id(employee.id)
            has_newer_exit = active_exit is not None and active_exit.id != exit_obj.id

            latest_exit = await self.repo.get_exit_by_employee_id_raw(employee.id)
            if not has_newer_exit and latest_exit is not None and latest_exit.id != exit_obj.id:
                latest_created = getattr(latest_exit, "created_at", None)
                current_created = getattr(exit_obj, "created_at", None)
                latest_eff = getattr(latest_exit, "effective_date", None) or getattr(latest_exit, "last_working_date", None)
                if latest_created is not None and current_created is not None and latest_created > current_created:
                    has_newer_exit = True
                elif latest_eff is not None and effective_exit_date is not None and latest_eff > effective_exit_date:
                    has_newer_exit = True

            rehire_date_after_exit = False
            for date_attr in ("rehire_date", "date_of_joining", "joining_date", "hire_date"):
                tenure_start = getattr(employee, date_attr, None)
                if isinstance(tenure_start, datetime):
                    tenure_start = self._to_ist_date(tenure_start)
                if isinstance(tenure_start, date) and effective_exit_date and tenure_start > effective_exit_date:
                    rehire_date_after_exit = True
                    break

            emp_employment_status = str(getattr(employee, "employment_status", "") or "").upper()
            emp_status = str(getattr(employee, "status", "") or "").upper()
            emp_is_active = bool(getattr(employee, "is_active", False))
            emp_deactivated_at = getattr(employee, "deactivated_at", None)
            user_is_active = bool(getattr(user_obj, "is_active", False)) if user_obj is not None else False
            user_account_status = str(getattr(user_obj, "account_status", "") or "").upper() if user_obj is not None else ""

            # Retain scalar identity and timestamp across transaction commits.
            employee_id = employee.id
            expected_deactivation_at = emp_deactivated_at

            if completed_before:
                is_reactivated_or_rehired = (
                    emp_is_active
                    or emp_employment_status != "EXITED"
                    or emp_status != "ARCHIVED"
                    or emp_deactivated_at is None
                    or user_is_active
                    or (user_obj is not None and user_account_status != "DEACTIVATED")
                    or has_newer_exit
                    or rehire_date_after_exit
                )

                if is_reactivated_or_rehired:
                    raise AppException(
                        message="Historical completed exit cannot deactivate a rehired or reactivated employee lifecycle.",
                        status_code=status.HTTP_409_CONFLICT,
                    )

                # Safe idempotent retry for an already-completed, still-deactivated exit:
                # preserve original deactivated_at and only retry token/cache revocations.
                if employee_user_id:
                    await self.auth_repo.revoke_all_user_refresh_tokens(employee_user_id)
                await self.session.commit()
            else:
                # First-time completion validations
                if has_newer_exit or rehire_date_after_exit:
                    raise AppException(
                        message="Exit record does not belong to the employee's current employment lifecycle.",
                        status_code=status.HTTP_409_CONFLICT,
                    )

                if not effective_exit_date:
                    raise AppException(
                        message="Authorized effective exit date is required before completing exit.",
                        status_code=status.HTTP_409_CONFLICT,
                    )

                if self._today_ist() < effective_exit_date:
                    raise AppException(
                        message="Exit cannot be completed before the authorized effective exit date.",
                        status_code=status.HTTP_409_CONFLICT,
                    )

                eligible_statuses = {
                    ExitStatus.HR_APPROVED.value,
                    ExitStatus.NOTICE_PERIOD.value,
                    ExitStatus.KNOWLEDGE_TRANSFER_PENDING.value,
                    ExitStatus.ASSET_RETURN_PENDING.value,
                    ExitStatus.NO_DUES_PENDING.value,
                    ExitStatus.EXIT_INTERVIEW_PENDING.value,
                    ExitStatus.FNF_PENDING.value,
                    ExitStatus.FNF_FINALIZED.value,
                    ExitStatus.SETTLED.value,
                }
                if exit_obj.status not in eligible_statuses:
                    raise AppException(
                        message="Exit must be approved before effective-date account deactivation.",
                        status_code=status.HTTP_409_CONFLICT,
                    )

                self._validate_transition(exit_obj.status, ExitStatus.COMPLETED.value)
                old_status = exit_obj.status
                exit_obj.status = ExitStatus.COMPLETED.value

                self.session.add(
                    create_audit_entry(
                        action="EXIT_EFFECTIVE_DATE_DEACTIVATION",
                        company_id=exit_obj.company_id,
                        user_id=actor_user_id,
                        actor_id=str(actor_user_id) if actor_user_id else None,
                        entity_type="EmployeeExit",
                        entity_id=str(exit_uuid),
                        details="Employment access deactivated on or after the authorized effective date.",
                        metadata_json=json.dumps({"from_status": old_status, "to_status": ExitStatus.COMPLETED.value}),
                    )
                )

                # Deactivate and archive employee profile (preserving any existing deactivated_at)
                now_utc = datetime.now(timezone.utc)
                preserved_deactivated_at = now_utc
                expected_deactivation_at = preserved_deactivated_at
                await self.session.execute(
                    sa_update(Employee)
                    .where(Employee.id == exit_obj.employee_id, Employee.company_id == exit_obj.company_id)
                    .values(
                        employment_status="EXITED",
                        status="ARCHIVED",
                        is_active=False,
                        deactivated_at=preserved_deactivated_at,
                    )
                )

                # Deactivate User credentials, archive Manager profile & revoke JWT Refresh Tokens
                if employee_user_id:
                    await self.session.execute(
                        sa_update(User).where(User.id == employee_user_id).values(is_active=False, account_status="DEACTIVATED")
                    )
                    await self.session.execute(
                        sa_update(Manager).where(Manager.user_id == employee_user_id).values(status="ARCHIVED")
                    )
                    await self.auth_repo.revoke_all_user_refresh_tokens(employee_user_id)

                from app.attendance.services.roster_integration_hooks import cleanup_employee_future_rosters
                from app.attendance.utils.timezone import company_today, get_company_tz

                exit_cutoff = (
                    getattr(exit_obj, "effective_date", None)
                    or getattr(exit_obj, "last_working_date", None)
                    or company_today(await get_company_tz(self.session, str(exit_obj.company_id)))
                )
                await cleanup_employee_future_rosters(
                    self.session,
                    company_id=exit_obj.company_id,
                    employee_id=exit_obj.employee_id,
                    cutoff_date=exit_cutoff,
                    reason="Employment exit completed",
                    actor_user_id=actor_user_id,
                )

                await self.session.commit()

            if employee_user_id:
                # Lock fresh employee and user rows until external revocation completes.
                # Reactivation paths that update these rows must wait for this transaction.
                # Do not use expired ORM objects or a cached identity-map snapshot.
                fresh_emp_res = await self.session.execute(
                    select(Employee).where(
                        Employee.id == employee_id,
                        Employee.company_id == employee_company_id,
                        Employee.is_deleted.is_(False),
                    ).with_for_update().execution_options(populate_existing=True)
                )
                fresh_emp = fresh_emp_res.scalar_one_or_none()
                fresh_user_res = await self.session.execute(
                    select(User).where(User.id == employee_user_id)
                    .with_for_update().execution_options(populate_existing=True)
                )
                fresh_user = fresh_user_res.scalar_one_or_none()
                fresh_still_deactivated = (
                    fresh_emp is not None
                    and fresh_emp.user_id == employee_user_id
                    and not fresh_emp.is_active
                    and str(fresh_emp.employment_status or "").upper() == "EXITED"
                    and str(fresh_emp.status or "").upper() == "ARCHIVED"
                    and expected_deactivation_at is not None
                    and fresh_emp.deactivated_at == expected_deactivation_at
                    and fresh_user is not None
                    and fresh_user.company_id == employee_company_id
                    and not fresh_user.is_active
                    and str(fresh_user.account_status or "").upper() == "DEACTIVATED"
                )
                if not fresh_still_deactivated:
                    raise AppException(
                        message="Employee lifecycle changed; skipped historical session revocation.",
                        status_code=status.HTTP_409_CONFLICT,
                    )
                try:
                    revoked = await redis_client.revoke_user_tokens(employee_user_id)
                    if not revoked:
                        raise RuntimeError("Redis did not confirm token revocation")
                    from app.middleware.auth import invalidate_auth_active_cache
                    await invalidate_auth_active_cache(employee_user_id, employee_company_id)
                except Exception as exc:
                    logger.exception("complete_exit: token cache revocation failed", exc_info=exc)
                    raise AppException(
                        message="Account was deactivated, but session revocation could not be confirmed; retry the completion request.",
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    ) from exc
                # Release row locks only after revocation and cache invalidation.
                await self.session.commit()

            logger.info("complete_exit: success | deactivated user_id=%s", employee_user_id)
            full_exit = await self.repo.get_exit_by_id(exit_uuid)
            return ExitResponse.model_validate(full_exit)

        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("complete_exit: db error", exc_info=exc)
            raise DatabaseException() from exc
        except Exception:
            await self.session.rollback()
            raise


async def get_exit_service(
    session: AsyncSession = Depends(get_db_session),
) -> ExitService:
    return ExitService(
        session=session,
        repo=ExitRepository(session),
        auth_repo=AuthRepository(session),
        employee_repo=EmployeeRepository(session),
    )
