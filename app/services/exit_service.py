"""Exit Management service layer coordinating approvals, clearances, and termination lifecycles."""

from __future__ import annotations

import logging
import math
import uuid
from decimal import Decimal
from datetime import date, datetime, timedelta, timezone

from fastapi import Depends, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException, ConflictException, DatabaseException
from app.core.redis_client import redis_client
from app.core.exit_state_machine import (
    ExitStatus,
    validate_transition,
    is_terminal,
    ACTIVE_STATUSES,
)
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
from sqlalchemy import select

logger = logging.getLogger(__name__)
INDIA_TIMEZONE = timezone(timedelta(hours=5, minutes=30))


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

    def _validate_transition(self, current_status: str, new_status: str) -> None:
        """Validate status transition using centralized state machine."""
        result = validate_transition(current_status, new_status)
        if not result.allowed:
            raise AppException(message=result.reason or f"Invalid status transition from {current_status} to {new_status}", status_code=status.HTTP_400_BAD_REQUEST)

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
        await self.repo.update_exit_status(
            exit_obj.id, target, actor_user_id=actor_user_id, **fields
        )
        exit_obj.status = target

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
            employee_id=None,  # Will be derived from user_id
            user_id=user_id,
            payload=payload,
            is_hr_initiated=False,
            actor_user_id=user_id,
            actor_role="employee",
        )

    async def hr_initiate_exit(self, payload: ExitInitiationRequest, actor_user_id: uuid.UUID, actor_role: str) -> ExitResponse:
        """HR/Admin-initiated exit (termination, retirement, contract end, etc.)."""
        if actor_role not in {"hr_admin"}:
            raise AppException(message="Only HR/Admin can initiate exits on behalf of employees.", status_code=status.HTTP_403_FORBIDDEN)
        
        if not payload.employee_id:
            raise AppException(message="employee_id is required for HR-initiated exits.", status_code=status.HTTP_400_BAD_REQUEST)
        
        # Validate the target employee exists and belongs to same tenant
        target_employee = await self.employee_repo.get_by_id(payload.employee_id)
        if not target_employee:
            raise AppException(message="Target employee not found.", status_code=status.HTTP_404_NOT_FOUND)
        
        actor_employee = await self.employee_repo.get_by_user_id(actor_user_id)
        if not actor_employee:
            raise AppException(message="Actor employee profile not found.", status_code=status.HTTP_404_NOT_FOUND)
        
        if actor_role == "super_admin" or target_employee.company_id != actor_employee.company_id:
            raise AppException(message="Cannot initiate exit for employee in different company.", status_code=status.HTTP_403_FORBIDDEN)
        
        # Check for existing active exit
        existing = await self.repo.get_active_exit_by_employee_id(payload.employee_id)
        if existing:
            raise ConflictException(message="Employee already has an active exit request.")
        
        return await self._initiate_exit(
            employee_id=payload.employee_id,
            user_id=target_employee.user_id,
            payload=payload,
            is_hr_initiated=True,
            actor_user_id=actor_user_id,
            actor_role=actor_role,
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
        logger.info("_initiate_exit | hr_initiated=%s | actor=%s | exit_type=%s", is_hr_initiated, actor_user_id, payload.exit_type)
        try:
            # Determine employee
            if employee_id:
                employee = await self.employee_repo.get_by_id(employee_id)
            else:
                employee = await self.employee_repo.get_by_user_id(user_id) if user_id else None
            
            if not employee:
                raise AppException(message="Employee profile not found.", status_code=status.HTTP_404_NOT_FOUND)

            # For HR-initiated exits, validate mandatory fields
            if is_hr_initiated:
                if payload.exit_type in {"termination", "layoff", "probation_failure"} and not payload.reason:
                    raise AppException(message=f"Reason is mandatory for {payload.exit_type}.", status_code=status.HTTP_400_BAD_REQUEST)
                if payload.exit_type == "retirement" and not payload.effective_date:
                    raise AppException(message="Effective date is mandatory for retirement.", status_code=status.HTTP_400_BAD_REQUEST)
                if payload.exit_type == "contract_end" and not payload.effective_date:
                    raise AppException(message="Effective date is mandatory for contract end.", status_code=status.HTTP_400_BAD_REQUEST)
                
                # HR-initiated exits may not have personal_email/phone - use employee's record
                personal_email = payload.personal_email or employee.personal_email
                personal_phone = payload.personal_phone or employee.phone
            else:
                # Employee resignation - personal_email/phone are required (validated by schema)
                personal_email = payload.personal_email
                personal_phone = payload.personal_phone

            # Check for existing active resignation request (non-terminal)
            existing = await self.repo.get_active_exit_by_employee_id(employee.id)
            if existing:
                raise ConflictException(message="Employee already has an active exit request pending or in progress.")

            # Determine notice period
            notice_days = payload.notice_period_days_required or getattr(employee, "notice_period_days", 30) or 30
            
            # For certain HR-initiated types, notice may be waived or different
            if is_hr_initiated and payload.exit_type in {"termination", "layoff", "probation_failure", "death"}:
                # These may have immediate effect or different notice rules
                if payload.notice_waived:
                    notice_days = 0
            elif payload.exit_type == "retirement":
                # Retirement typically follows standard notice
                pass
            elif payload.exit_type == "contract_end":
                # Contract end follows contract terms
                pass

            # Determine initial status based on exit type and initiation
            if is_hr_initiated:
                if payload.exit_type in {"termination", "layoff", "probation_failure", "death"}:
                    # HR-initiated involuntary exits go directly to HR_APPROVED (HR is the initiator)
                    initial_status = ExitStatus.HR_APPROVED.value
                else:
                    # Retirement, contract_end, mutual_separation - may need manager acknowledgment
                    initial_status = ExitStatus.PENDING_MANAGER_APPROVAL.value
            else:
                # Employee resignation - starts pending manager approval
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
                "notice_waived": payload.notice_waived,
                "notice_buyout": payload.notice_buyout,
                "status": initial_status,
                "exit_type": payload.exit_type,
                "effective_date": payload.effective_date,
                "initiated_by": actor_user_id if is_hr_initiated else None,
                "initiated_by_role": actor_role if is_hr_initiated else None,
            }

            exit_obj = await self.repo.create_exit(**exit_kwargs)

            # Seed legacy clearance summary (for backward compatibility)
            await self.repo.upsert_clearance(exit_obj.id, {
                "it_clearance": False,
                "hr_clearance": is_hr_initiated,  # HR clearance auto-granted for HR-initiated
                "finance_clearance": False,
                "admin_clearance": False,
                "manager_clearance": False,
                "security_clearance": False,
            })

            # Initialize auditable departmental clearances
            await self.repo.initialize_departmental_clearances(exit_obj.id)
            
            # For HR-initiated, auto-approve HR clearance
            if is_hr_initiated:
                await self.repo.upsert_departmental_clearance(exit_obj.id, "HR", {
                    "status": "APPROVED",
                    "approver_id": actor_user_id,
                    "approver_role": actor_role,
                    "actioned_at": datetime.now(timezone.utc),
                    "comments": f"Auto-approved by HR initiator ({actor_role})",
                })
                # Also update legacy summary
                await self.repo.upsert_clearance(exit_obj.id, {"hr_clearance": True})

            await self.repo.upsert_kt(exit_obj.id, {
                "projects_handed_over": "Pending Handover Description",
                "is_completed": False,
            })

            # Query actual assigned assets from Asset Management
            assigned_assets_res = await self.session.execute(
                select(Asset).where(
                    Asset.employee_id == employee.id,
                    Asset.status == "assigned",
                    Asset.is_deleted == False
                )
            )
            assigned_assets = assigned_assets_res.scalars().all()

            # Create asset return entries from actual assignments
            for asset in assigned_assets:
                asset_name = f"{asset.name} ({asset.tag})"
                if asset.category:
                    asset_name += f" - {asset.category.title()}"
                await self.repo.upsert_asset_return(exit_obj.id, asset_name, {"return_status": "PENDING"})

            # If no assets assigned, do NOT create a placeholder - checklist stays empty
            # Frontend should handle empty state appropriately

            await self.session.commit()

            full_exit = await self.repo.get_exit_by_id(exit_obj.id)
            return ExitResponse.model_validate(full_exit)

        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("_initiate_exit: db error", exc_info=exc)
            raise DatabaseException() from exc
        logger.info("submit_resignation | user_id=%s | last_date=%s", user_id, payload.last_working_date)
        try:
            employee = await self.employee_repo.get_by_user_id(user_id)
            if not employee:
                raise AppException(message="Employee profile not found.", status_code=status.HTTP_404_NOT_FOUND)

            # Check for existing active resignation request (non-terminal)
            existing = await self.repo.get_active_exit_by_employee_id(employee.id)
            if existing:
                raise ConflictException(message="You already have an active resignation request pending or in progress.")

            # Also check for rejected exits that could be re-applied
            rejected = await self.repo.get_exit_by_employee_id_raw(employee.id)
            if rejected and rejected.status in {"MANAGER_REJECTED", "HR_REJECTED"}:
                # Allow re-application by creating new exit (handled by the check above since rejected is not "active")
                pass

            exit_kwargs = {
                "employee_id": employee.id,
                "last_working_date": payload.last_working_date,
                "reason": payload.reason,
                "comments": payload.comments,
                "personal_email": payload.personal_email,
                "personal_phone": payload.personal_phone,
                "status": ExitStatus.SUBMITTED.value,
            }

            exit_obj = await self.repo.create_exit(**exit_kwargs)

            # Seed legacy clearance summary (for backward compatibility)
            await self.repo.upsert_clearance(exit_obj.id, {
                "it_clearance": False,
                "hr_clearance": False,
                "finance_clearance": False,
                "admin_clearance": False,
                "manager_clearance": False,
                "security_clearance": False,
            })

            # Initialize auditable departmental clearances
            await self.repo.initialize_departmental_clearances(exit_obj.id)

            await self.repo.upsert_kt(exit_obj.id, {
                "projects_handed_over": "Pending Handover Description",
                "is_completed": False,
            })

            # Query actual assigned assets from Asset Management
            assigned_assets_res = await self.session.execute(
                select(Asset).where(
                    Asset.employee_id == employee.id,
                    Asset.status == "assigned",
                    Asset.is_deleted == False
                )
            )
            assigned_assets = assigned_assets_res.scalars().all()

            # Create asset return entries from actual assignments
            for asset in assigned_assets:
                asset_name = f"{asset.name} ({asset.tag})"
                if asset.category:
                    asset_name += f" - {asset.category.title()}"
                await self.repo.upsert_asset_return(exit_obj.id, asset_name, {"return_status": "PENDING"})

            # If no assets assigned, do NOT create a placeholder - checklist stays empty
            # Frontend should handle empty state appropriately

            await self.session.commit()

            full_exit = await self.repo.get_exit_by_id(exit_obj.id)
            return ExitResponse.model_validate(full_exit)

        except (AppException, ConflictException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("submit_resignation: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_my_request(self, user_id: uuid.UUID) -> ExitResponse:
        try:
            employee = await self.employee_repo.get_by_user_id(user_id)
            if not employee:
                raise AppException(message="Employee profile not found.", status_code=status.HTTP_404_NOT_FOUND)

            exit_obj = await self.repo.get_exit_by_employee_id_raw(employee.id)
            if not exit_obj:
                raise AppException(message="No resignation request found.", status_code=status.HTTP_404_NOT_FOUND)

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

            exit_obj = await self.repo.get_active_exit_by_employee_id(employee.id)
            if not exit_obj:
                raise AppException(message="No active resignation request found to cancel.", status_code=status.HTTP_404_NOT_FOUND)

            # Validate transition using state machine
            await self._advance_exit_status(exit_obj, ExitStatus.CANCELLED.value, actor_user_id=user_id)
            await self.session.commit()

        except AppException:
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

            # Validate manager authorization: actor must be the employee's reporting manager
            manager_employee = await self.employee_repo.get_by_user_id(actor_user_id)
            if not manager_employee:
                raise AppException(message="Manager profile not found.", status_code=status.HTTP_403_FORBIDDEN)
            
            exit_employee = await self.employee_repo.get_by_id(exit_obj.employee_id)
            if not exit_employee:
                raise AppException(message="Exit employee not found.", status_code=status.HTTP_404_NOT_FOUND)
            
            # Check direct reporting relationship
            if exit_employee.manager_id != manager_employee.id:
                # Check for delegated approval (if implemented via role metadata or separate delegation table)
                is_delegated = False
                if manager_employee.role_metadata and manager_employee.role_metadata.get("delegated_approvals"):
                    delegated_ids = manager_employee.role_metadata.get("delegated_approvals", [])
                    if str(exit_employee.id) in delegated_ids:
                        is_delegated = True
                if not is_delegated:
                    raise AppException(message="Access denied: not your direct report and no delegation found.", status_code=status.HTTP_403_FORBIDDEN)

            target_status = ExitStatus.PENDING_HR_APPROVAL.value
            await self._advance_exit_status(exit_obj, target_status, actor_user_id=actor_user_id, manager_remarks=remarks)
            
            # Automatically check manager clearance box
            await self.repo.upsert_clearance(exit_uuid, {"manager_clearance": True})

            await self.session.commit()
            full_exit = await self.repo.get_exit_by_id(exit_uuid)
            return ExitResponse.model_validate(full_exit)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("manager_approve: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def manager_reject(self, exit_uuid: uuid.UUID, remarks: str | None, actor_user_id: uuid.UUID) -> ExitResponse:
        logger.info("manager_reject | exit_id=%s | actor=%s", exit_uuid, actor_user_id)
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            # Validate manager authorization: actor must be the employee's reporting manager
            manager_employee = await self.employee_repo.get_by_user_id(actor_user_id)
            if not manager_employee:
                raise AppException(message="Manager profile not found.", status_code=status.HTTP_403_FORBIDDEN)
            
            exit_employee = await self.employee_repo.get_by_id(exit_obj.employee_id)
            if not exit_employee:
                raise AppException(message="Exit employee not found.", status_code=status.HTTP_404_NOT_FOUND)
            
            # Check direct reporting relationship
            if exit_employee.manager_id != manager_employee.id:
                is_delegated = False
                if manager_employee.role_metadata and manager_employee.role_metadata.get("delegated_approvals"):
                    delegated_ids = manager_employee.role_metadata.get("delegated_approvals", [])
                    if str(exit_employee.id) in delegated_ids:
                        is_delegated = True
                if not is_delegated:
                    raise AppException(message="Access denied: not your direct report and no delegation found.", status_code=status.HTTP_403_FORBIDDEN)

            # Validate transition using state machine
            await self._advance_exit_status(exit_obj, ExitStatus.MANAGER_REJECTED.value, actor_user_id=actor_user_id, manager_remarks=remarks)
            await self.session.commit()
            full_exit = await self.repo.get_exit_by_id(exit_uuid)
            return ExitResponse.model_validate(full_exit)
        except AppException:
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
            offset = (page - 1) * limit
            exits = await self.repo.list_exits(
                status=status_filter,
                search=search,
                limit=limit,
                offset=offset,
                company_id=company_id,
            )
            total = await self.repo.count_exits(
                status=status_filter,
                search=search,
                company_id=company_id,
            )

            items = []
            for e in exits:
                items.append({
                    "id": e.id,
                    "employee_id": e.employee_id,
                    "employee_name": f"{e.employee.first_name} {e.employee.last_name}",
                    "employee_code": e.employee.employee_id,
                    "department": e.employee.department,
                    "status": e.status,
                    "last_working_date": e.last_working_date,
                    "reason": e.reason,
                    "created_at": e.created_at,
                })

            pages = math.ceil(total / limit) if limit > 0 else 0
            return ExitListResponse(items=items, total=total, page=page, limit=limit, pages=pages)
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
        logger.info("hr_approve | exit_id=%s", exit_uuid)
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            # Validate transition using state machine
            await self._advance_exit_status(exit_obj, ExitStatus.HR_APPROVED.value, actor_user_id=actor_user_id, hr_remarks=remarks)
            await self.repo.upsert_clearance(exit_uuid, {"hr_clearance": True})

            await self.session.commit()
            full_exit = await self.repo.get_exit_by_id(exit_uuid)
            return ExitResponse.model_validate(full_exit)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("hr_approve: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def hr_reject(self, exit_uuid: uuid.UUID, remarks: str | None, actor_user_id: uuid.UUID | None = None) -> ExitResponse:
        logger.info("hr_reject | exit_id=%s", exit_uuid)
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            # Validate transition using state machine (HR rejection goes to HR_REJECTED)
            await self._advance_exit_status(exit_obj, ExitStatus.HR_REJECTED.value, actor_user_id=actor_user_id, hr_remarks=remarks)
            await self.session.commit()
            full_exit = await self.repo.get_exit_by_id(exit_uuid)
            return ExitResponse.model_validate(full_exit)
        except AppException:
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

            # Validate transition using state machine
            await self._advance_exit_status(exit_obj, ExitStatus.NOTICE_PERIOD.value, actor_user_id=actor_user_id)
            
            # Switch employee status to NOTICE_PERIOD
            from sqlalchemy import update as sa_update
            from app.models.employee import Employee
            await self.session.execute(
                sa_update(Employee).where(Employee.id == exit_obj.employee_id).values(employment_status="NOTICE_PERIOD")
            )

            await self.session.commit()
            full_exit = await self.repo.get_exit_by_id(exit_uuid)
            return ExitResponse.model_validate(full_exit)

        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("start_notice_period: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Knowledge Transfer, Assets & Clearances
    # ------------------------------------------------------------------

    async def complete_kt(self, exit_uuid: uuid.UUID, payload: KTCreate) -> KTResponse:
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            data = payload.model_dump()
            if payload.is_completed and not payload.completion_date:
                data["completion_date"] = date.today()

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
        except AppException:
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
        """Update asset return status and sync with canonical Asset Inventory.
        
        When an asset is marked RETURNED, this also updates the Asset record
        and creates an AssetAssignmentHistory entry for audit trail.
        """
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            # Find the asset return record
            asset_return = await self.repo.get_asset_return_by_name(exit_uuid, payload.asset_name)
            if not asset_return:
                raise AppException(message="Asset return record not found.", status_code=status.HTTP_404_NOT_FOUND)

            data = payload.model_dump(exclude={"asset_name"})
            if payload.return_status == "RETURNED" and not payload.return_date:
                data["return_date"] = date.today()

            # Update the exit asset return record
            for k, v in data.items():
                setattr(asset_return, k, v)

            # If marking as RETURNED, also update canonical Asset Inventory
            if payload.return_status == "RETURNED":
                # Find the actual asset by matching name/tag
                # The asset_name format is "{name} ({tag}) - {category}"
                asset_name_parts = payload.asset_name.split(" (")
                if len(asset_name_parts) >= 2:
                    asset_tag = asset_name_parts[1].split(")")[0]
                    asset_res = await self.session.execute(
                        select(Asset).where(
                            Asset.tag == asset_tag,
                            Asset.employee_id == exit_obj.employee_id,
                            Asset.status == "assigned",
                            Asset.is_deleted == False
                        )
                    )
                    asset = asset_res.scalars().first()
                    
                    if asset:
                        # Update asset status to available
                        asset.status = "available"
                        asset.employee_id = None
                        asset.assigned_at = None
                        
                        # Create assignment history entry
                        from app.models.asset.assignment import AssetAssignmentHistory
                        history = AssetAssignmentHistory(
                            asset_id=asset.id,
                            employee_name=f"{exit_obj.employee.first_name} {exit_obj.employee.last_name}",
                            department=exit_obj.employee.department,
                            assign_date=asset.assigned_at.date() if asset.assigned_at else date.today(),
                            actual_return_date=date.today(),
                            notes=f"Returned during exit process by user {actor_user_id}"
                        )
                        self.session.add(history)
                        
                        # Add to asset timeline
                        if asset.timeline is None:
                            asset.timeline = []
                        asset.timeline.append({
                            "event": "returned_on_exit",
                            "date": date.today().isoformat(),
                            "actor_id": str(actor_user_id),
                            "exit_id": str(exit_uuid),
                            "notes": "Asset returned as part of employee exit process"
                        })
                    else:
                        logger.warning(f"Asset with tag {asset_tag} not found for exit {exit_uuid}")

            # Move the case forward from the asset stage only when every known
            # exit asset is returned. Payroll can proceed independently.
            if exit_obj.status in {
                ExitStatus.HR_APPROVED.value,
                ExitStatus.NOTICE_PERIOD.value,
                ExitStatus.KNOWLEDGE_TRANSFER_PENDING.value,
                ExitStatus.ASSET_RETURN_PENDING.value,
            }:
                return_rows = await self.repo.get_asset_returns_by_exit_id(exit_uuid)
                target_status = (
                    ExitStatus.ASSET_RETURN_PENDING.value
                    if any(item.return_status == "PENDING" for item in return_rows)
                    else ExitStatus.NO_DUES_PENDING.value
                )
                await self._advance_exit_status(exit_obj, target_status, actor_user_id=actor_user_id)

            await self.session.commit()
            return AssetReturnResponse.model_validate(asset_return)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("return_asset: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def update_clearance(self, exit_uuid: uuid.UUID, payload: ClearanceUpdate, actor_user_id: uuid.UUID, actor_role: str) -> ClearanceResponse:
        """Update departmental clearance with auditable approval records.
        
        Each department approval creates/updates a DepartmentalClearance record
        with approver identity, timestamp, comments, and evidence reference.
        Also updates legacy ClearanceRequest summary fields for backward compatibility.
        """
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            data = {k: v for k, v in payload.model_dump().items() if v is not None}
            role_by_field = {
                "it_clearance": {"it_admin"},
                "hr_clearance": {"hr_admin"},
                "finance_clearance": {"finance_admin", "payroll_admin"},
                "admin_clearance": {"org_owner", "hr_admin"},
                "manager_clearance": {"manager"},
                "security_clearance": {"it_admin"},
            }
            dept_mapping = {
                "it_clearance": "IT", "hr_clearance": "HR", "finance_clearance": "FINANCE",
                "admin_clearance": "ADMIN", "manager_clearance": "MANAGER", "security_clearance": "SECURITY",
            }
            for field in data:
                if actor_role not in role_by_field[field]:
                    raise AppException(
                        message=f"Role '{actor_role}' cannot approve {dept_mapping[field]} clearance.",
                        status_code=status.HTTP_403_FORBIDDEN,
                    )
                if field == "manager_clearance":
                    manager = await self.employee_repo.get_by_user_id(actor_user_id)
                    target = await self.employee_repo.get_by_id(exit_obj.employee_id)
                    if not manager or not target or target.manager_id != manager.id or manager.company_id != exit_obj.company_id:
                        raise AppException(
                            message="Manager clearance is limited to direct reports.",
                            status_code=status.HTTP_403_FORBIDDEN,
                        )
            
            # Update legacy summary fields
            legacy_data = {}
            for field, value in data.items():
                if field in dept_mapping and value is not None:
                    dept = dept_mapping[field]
                    status_val = "APPROVED" if value else "PENDING"
                    
                    # Create/update auditable departmental clearance
                    await self.repo.upsert_departmental_clearance(exit_uuid, dept, {
                        "status": status_val,
                        "approver_id": actor_user_id,
                        "approver_role": actor_role,
                        "actioned_at": datetime.now(timezone.utc),
                        "comments": f"{'Approved' if value else 'Pending'} by {actor_role}",
                    })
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
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_clearance: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Exit Interview & FNF
    # ------------------------------------------------------------------

    async def submit_exit_interview(self, exit_uuid: uuid.UUID, payload: ExitInterviewCreate) -> ExitInterviewResponse:
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            interview = await self.repo.upsert_exit_interview(exit_uuid, payload.model_dump())
            await self.session.commit()
            return ExitInterviewResponse.model_validate(interview)
        except AppException:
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

            from app.services.fnf_calculation_service import FnfCalculationService
            fnf_calc = FnfCalculationService(self.session)
            return await fnf_calc.calculate_fnf_preview(exit_uuid)
        except AppException:
            raise
        except Exception as exc:
            logger.exception("get_fnf_preview error", exc_info=exc)
            raise AppException(message=f"Failed to calculate FNF preview: {str(exc)}", status_code=status.HTTP_400_BAD_REQUEST)

    @staticmethod
    def _sync_legacy_fnf_projection(legacy_fnf: FnfSettlement, payroll_fnf) -> None:
        """Copy display fields from Payroll V2; never calculate or pay here."""
        breakup = payroll_fnf.settlement_breakup if isinstance(payroll_fnf.settlement_breakup, dict) else {}

        def amount(key: str) -> Decimal:
            return Decimal(str(breakup.get(key, 0) or 0))

        legacy_fnf.payroll_settlement_id = payroll_fnf.id
        legacy_fnf.last_salary = amount("last_salary")
        legacy_fnf.pending_salary = amount("pending_salary")
        legacy_fnf.leave_encashment = amount("leave_encashment")
        legacy_fnf.gratuity = amount("gratuity")
        legacy_fnf.bonus = amount("bonus")
        legacy_fnf.incentives = amount("incentives")
        legacy_fnf.recoveries = Decimal("0.00")
        legacy_fnf.notice_recovery = amount("notice_recovery")
        legacy_fnf.asset_recovery = amount("asset_recovery")
        legacy_fnf.loan_recovery = amount("total_loan_recovery_paise") / Decimal("100")
        legacy_fnf.other_deductions = sum(
            (amount(key) for key in ("salary_advance_recovery", "statutory_pf", "statutory_esi", "professional_tax", "tds", "other_deductions")),
            Decimal("0.00"),
        )
        legacy_fnf.net_payable_amount = Decimal(int(payroll_fnf.net_payable_paise or 0)) / Decimal("100")
        legacy_fnf.payment_status = "PAID" if str(payroll_fnf.payment_status or "").upper() == "PAID" else "PENDING"
        legacy_fnf.payment_date = payroll_fnf.payment_date
        legacy_fnf.status = payroll_fnf.status
        legacy_fnf.payment_reference = payroll_fnf.payment_reference
        legacy_fnf.payment_utr = payroll_fnf.payment_utr
        legacy_fnf.payment_confirmed_by = payroll_fnf.payment_confirmed_by
        legacy_fnf.payment_confirmed_at = payroll_fnf.payment_confirmed_at
        legacy_fnf.statement_path = payroll_fnf.statement_path
        legacy_fnf.settlement_breakup = breakup
        legacy_fnf.settled_at = payroll_fnf.settled_at
        legacy_fnf.generated_letters_json = payroll_fnf.generated_letters_json

    async def _lock_fnf_payment_identifiers(self, identifiers: set[str]) -> None:
        """Serialize payment-reference/UTR checks across settlements on PostgreSQL."""
        import hashlib
        from sqlalchemy import text

        bind = self.session.get_bind()
        dialect = getattr(getattr(bind, "dialect", None), "name", None)
        if dialect != "postgresql":
            return
        lock_ids = {
            int.from_bytes(hashlib.sha256(("exit-fnf-payment:" + value).encode("utf-8")).digest()[:8], "big", signed=True)
            for value in identifiers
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
        # Kept below temporarily as migration-era source context; unreachable.
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            # Authorization: only authorized organization payroll/finance/HR approvers (NEVER Super Admin)
            if str(actor_role or "").lower() not in {"org_owner", "finance_admin", "hr_admin", "payroll_admin", "executive", "admin"}:
                raise AppException(message="Only authorized organization Finance/HR approvers can confirm FNF payments.", status_code=status.HTTP_403_FORBIDDEN)

            fnf = await self.repo.get_fnf_by_exit_id(exit_uuid)
            if not fnf:
                raise AppException(message="FNF settlement not found.", status_code=status.HTTP_404_NOT_FOUND)

            # Validate FNF is finalized and payment not already confirmed
            if str(fnf.payment_status or "").upper() == "PAID":
                raise AppException(message="Payment already confirmed for this settlement.", status_code=status.HTTP_409_CONFLICT)

            if str(fnf.status or "").upper() not in {"FINALIZED", "PAYMENT_PENDING", "PARTIALLY_PAID"}:
                raise AppException(
                    message=f"FNF settlement must be APPROVED and FINALIZED before payment confirmation (current: '{fnf.status}').",
                    status_code=status.HTTP_409_CONFLICT,
                )

            clean_ref = str(payment_reference or "").strip()
            clean_utr = str(bank_utr or "").strip()
            if len(clean_ref) < 4 or len(clean_utr) < 4:
                raise AppException(message="Payment reference and bank UTR are required for manual reconciliation.", status_code=status.HTTP_400_BAD_REQUEST)
            if payment_date > datetime.now(INDIA_TIMEZONE).date():
                raise AppException(message="Payment date cannot be in the future.", status_code=status.HTTP_400_BAD_REQUEST)

            from app.services.payroll.money import rupees_to_paise
            from app.api.payroll.permissions import enforce_maker_checker
            from app.models.payroll_models import PayrollPaymentTransaction
            from app.services.payroll.attendance_integration_service import _table_available

            expected_paise = rupees_to_paise(fnf.net_payable_amount)
            actual_paise = rupees_to_paise(payment_amount)
            if expected_paise != actual_paise:
                raise AppException(
                    message=f"Payment amount mismatch. Expected: {expected_paise} paise, Provided: {actual_paise} paise",
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )

            # Serialize both values before checking for duplicates across settlements.
            await self._lock_fnf_payment_identifiers({clean_ref, clean_utr})

            # Check for duplicate payment reference across settlements
            from app.models.exit import FnfSettlement
            from sqlalchemy import or_, select
            existing_payment = await self.session.execute(
                select(FnfSettlement).where(
                    or_(
                        FnfSettlement.payment_reference.in_([clean_ref, clean_utr]),
                        FnfSettlement.payment_utr.in_([clean_ref, clean_utr]),
                    ),
                    FnfSettlement.id != fnf.id,
                )
            )
            if existing_payment.scalars().first():
                raise AppException(message="Payment reference already used.", status_code=status.HTTP_409_CONFLICT)

            # Maker-checker guard when maker attribution exists on exit
            exit_maker_ids = [getattr(exit_obj, "initiated_by_user_id", None)]
            if any(exit_maker_ids):
                await enforce_maker_checker(
                    self.session,
                    entity_type="FnfSettlement",
                    entity_id=fnf.id,
                    company_id=exit_obj.company_id,
                    maker_ids=exit_maker_ids,
                    approver_id=actor_user_id,
                    actor_role=actor_role,
                    action="PAYMENT_RECONCILE",
                    before_status=fnf.status,
                    reason=remarks or f"FnF UTR {clean_ref}",
                )

            old_fnf_status = fnf.status
            # Update payment status with audit trail
            fnf.payment_status = "PAID"
            fnf.payment_date = payment_date
            fnf.payment_reference = clean_ref
            fnf.payment_utr = clean_utr
            fnf.payment_confirmed_by = actor_user_id
            fnf.payment_confirmed_at = datetime.now(timezone.utc)
            fnf.payment_remarks = remarks

            fnf.status = "SETTLED"
            exit_obj.fnf_status = "SETTLED"

            if exit_obj.company_id is not None and await _table_available(self.session, "payroll_payment_transactions"):
                now_ts = datetime.now(timezone.utc)
                self.session.add(
                    PayrollPaymentTransaction(
                        id=uuid.uuid4(),
                        company_id=exit_obj.company_id,
                        entity_type="FNF",
                        employee_id=exit_obj.employee_id,
                        idempotency_key=f"exit-fnf:{fnf.id}:{clean_ref}",
                        payment_mode="BANK_TRANSFER",
                        expected_amount_paise=actual_paise,
                        paid_amount_paise=actual_paise,
                        status="PAID",
                        transaction_reference=clean_ref,
                        utr_number=clean_utr,
                        evidence_notes=remarks or "Verified Exit FnF payment",
                        initiated_by=actor_user_id,
                        initiated_at=now_ts,
                        reconciled_by=actor_user_id,
                        reconciled_at=now_ts,
                        payment_date=now_ts.date(),
                        is_immutable=True,
                        metadata_json={"currency": "INR", "legacy_fnf_id": str(fnf.id)},
                    )
                )

            # Create audit log entry
            from app.services.payroll.audit_service import PayrollAuditService
            await PayrollAuditService.log_event(
                session=self.session,
                entity_type="FnfSettlement",
                entity_id=fnf.id,
                action="PAYMENT_RECONCILED_MANUALLY",
                company_id=exit_obj.company_id,
                actor_id=actor_user_id,
                actor_role=actor_role,
                before_status=old_fnf_status,
                after_status="SETTLED",
                reason=f"Manual payment reconciliation: {clean_ref}, Amount: {payment_amount}",
                extra_data={
                    "payment_reference": payment_reference,
                    "payment_amount": str(payment_amount),
                    "payment_date": payment_date.isoformat(),
                    "bank_utr": bank_utr,
                }
            )

            await self.session.commit()
            return FnfResponse.model_validate(fnf)

        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("confirm_fnf_payment: db error", exc_info=exc)
            raise DatabaseException() from exc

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
            allowed_roles = {"org_owner", "finance_admin", "hr_admin", "payroll_admin", "executive", "admin"}
            if str(actor_role or "").lower() not in allowed_roles:
                raise AppException(message="Only authorized Finance or Payroll approvers can reconcile FnF payments.", status_code=403)
            legacy_fnf = await self.repo.get_fnf_by_exit_id(exit_uuid)
            clean_ref = str(payment_reference or "").strip()
            clean_utr = str(bank_utr or "").strip()
            if len(clean_ref) < 4 or len(clean_utr) < 4:
                raise AppException(message="Payment reference and bank UTR are required for reconciliation.", status_code=422)
            if payment_date > datetime.now(INDIA_TIMEZONE).date():
                raise AppException(message="Payment date cannot be in the future.", status_code=422)
            if legacy_fnf is not None and str(legacy_fnf.payment_status or "").upper() == "PAID":
                raise AppException(message="Payment already reconciled for this settlement.", status_code=409)
            if legacy_fnf is None or legacy_fnf.payroll_settlement_id is None:
                raise AppException(message="No linked Payroll V2 settlement exists for this exit.", status_code=409)

            from app.models.payroll_models import FullAndFinalSettlement
            payroll_result = await self.session.execute(
                select(FullAndFinalSettlement)
                .where(
                    FullAndFinalSettlement.id == legacy_fnf.payroll_settlement_id,
                    FullAndFinalSettlement.exit_id == exit_uuid,
                    FullAndFinalSettlement.company_id == exit_obj.company_id,
                )
                .with_for_update()
            )
            payroll_fnf = payroll_result.scalar_one_or_none()
            if payroll_fnf is None:
                raise AppException(message="Linked Payroll V2 settlement was not found for this tenant.", status_code=409)
            if str(payroll_fnf.payment_status or "").upper() == "PAID":
                raise AppException(message="Payment already reconciled for this settlement.", status_code=409)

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
                user_role=actor_role,
                company_id=exit_obj.company_id,
                commit=False,
            )
            self._sync_legacy_fnf_projection(legacy_fnf, payroll_fnf)
            exit_obj.fnf_status = payroll_fnf.payment_status
            await self.session.commit()
            return FnfResponse.model_validate(legacy_fnf)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("confirm_fnf_payment: db error", exc_info=exc)
            raise DatabaseException() from exc
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                await self.session.rollback()
                raise AppException(message=str(exc.detail), status_code=exc.status_code) from exc
            raise

    async def reconcile_fnf_ledgers(self, exit_uuid: uuid.UUID, prefer_legacy: bool | None = None, actor_user_id: uuid.UUID | None = None) -> dict:
        """Inspect legacy and Payroll V2 FnF ledgers without changing money.

        Historical mismatches require an authorized, evidence-backed resolution;
        this method deliberately never selects a winner, creates a shadow
        settlement, or overwrites either ledger.
        """
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)

            legacy_fnf = await self.repo.get_fnf_by_exit_id(exit_uuid)
            from app.models.payroll_models import FullAndFinalSettlement
            v2_fnf_res = await self.session.execute(
                select(FullAndFinalSettlement).where(
                    FullAndFinalSettlement.exit_id == exit_uuid,
                    FullAndFinalSettlement.company_id == exit_obj.company_id,
                ).with_for_update(read=True)
            )
            v2_rows = v2_fnf_res.scalars().all()
            v2_fnf = v2_rows[0] if len(v2_rows) == 1 else None
            conflicts: list[str] = []
            if len(v2_rows) > 1:
                conflicts.append("multiple_payroll_settlements_for_exit")
            if legacy_fnf is not None and v2_fnf is None:
                conflicts.append("legacy_settlement_has_no_payroll_link")
            if legacy_fnf is None and v2_fnf is not None:
                conflicts.append("payroll_settlement_has_no_legacy_projection")
            if legacy_fnf is not None and v2_fnf is not None:
                if legacy_fnf.payroll_settlement_id != v2_fnf.id:
                    conflicts.append("settlement_link_mismatch")
                if int(Decimal(str(legacy_fnf.net_payable_amount or 0)) * 100) != int(v2_fnf.net_payable_paise or 0):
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
        except AppException:
            await self.session.rollback()
            raise
        except Exception as exc:
            await self.session.rollback()
            logger.exception("reconcile_fnf_ledgers error", exc_info=exc)
            raise AppException(message=f"Failed to reconcile FNF ledgers: {str(exc)}", status_code=status.HTTP_400_BAD_REQUEST)

    async def submit_fnf(self, exit_uuid: uuid.UUID, payload: FnfCreate) -> FnfResponse:
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)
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

            existing_fnf = await self.repo.get_fnf_by_exit_id(exit_uuid)
            if existing_fnf is not None and existing_fnf.payroll_settlement_id is None:
                raise AppException(
                    message="A historical legacy FnF exists without a Payroll V2 link; authorized reconciliation is required before continuing.",
                    status_code=status.HTTP_409_CONFLICT,
                )

            from app.models.payroll_models import FullAndFinalSettlement
            payroll_result = await self.session.execute(
                select(FullAndFinalSettlement)
                .where(
                    FullAndFinalSettlement.exit_id == exit_uuid,
                    FullAndFinalSettlement.company_id == exit_obj.company_id,
                )
                .with_for_update()
            )
            payroll_fnf = payroll_result.scalar_one_or_none()

            if payroll_fnf is None:
                if existing_fnf is not None:
                    raise AppException(
                        message="Legacy FnF and Payroll V2 records conflict; an authorized reconciliation is required.",
                        status_code=status.HTTP_409_CONFLICT,
                    )
                from app.schemas.payroll_v2.full_and_final import ExitDetails
                from app.services.payroll.full_and_final_service import FullAndFinalService

                exit_details = ExitDetails(
                    resignationDate=exit_obj.created_at.date(),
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
                    user_id=exit_obj.initiated_by,
                    user_role=exit_obj.initiated_by_role,
                    exit_id=exit_uuid,
                    initial_status="CALCULATED",
                    commit=False,
                )
            elif existing_fnf is not None and existing_fnf.payroll_settlement_id != payroll_fnf.id:
                raise AppException(
                    message="Exit FnF link does not match the Payroll V2 settlement; authorized reconciliation is required.",
                    status_code=status.HTTP_409_CONFLICT,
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
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("submit_fnf: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Document Generations
    # ------------------------------------------------------------------

    async def get_documents(self, exit_uuid: uuid.UUID) -> list[ExitDocumentResponse]:
        try:
            docs = await self.repo.get_documents_by_exit_id(exit_uuid)
            return [ExitDocumentResponse.model_validate(d) for d in docs]
        except SQLAlchemyError as exc:
            logger.exception("get_documents: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def generate_exit_documents(
        self, exit_uuid: uuid.UUID, actor_id: uuid.UUID | None = None,
    ) -> list[ExitDocumentResponse]:
        """Return real PDF exit letters, unlocked only by a SETTLED FnF."""
        logger.info("generate_exit_documents | exit_id=%s", exit_uuid)
        try:
            exit_obj = await self.repo.get_exit_by_id(exit_uuid)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)
            if exit_obj.status != "SETTLED":
                raise AppException(
                    message="Relieving and experience letters are locked until FnF is SETTLED.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            fnf = await self.repo.get_fnf_by_exit_id(exit_uuid)
            if fnf is not None:
                from app.services.fnf_workflow_service import FnFWorkflowService
                await FnFWorkflowService(self.session).settle_exit_fnf(
                    exit_uuid, actor_id=actor_id or exit_obj.employee.user_id,
                )
            documents = await self.repo.get_documents_by_exit_id(exit_uuid)
            if not documents:
                raise AppException(message="Settled exit documents were not found.", status_code=status.HTTP_404_NOT_FOUND)
            return [ExitDocumentResponse.model_validate(document) for document in documents]
        except AppException:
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
            exit_obj = await self.repo.get_exit_by_id(exit_uuid, for_update=True)
            if not exit_obj:
                raise AppException(message="Exit request not found.", status_code=status.HTTP_404_NOT_FOUND)
            completed_before = exit_obj.status == ExitStatus.COMPLETED.value
            effective_exit_date = exit_obj.effective_date or exit_obj.last_working_date
            if not completed_before and effective_exit_date and datetime.now(INDIA_TIMEZONE).date() < effective_exit_date:
                raise AppException(
                    message="Exit cannot be completed before the authorized effective exit date.",
                    status_code=status.HTTP_409_CONFLICT,
                )

            if not completed_before:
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
                    raise AppException(message="Exit must be approved before effective-date account deactivation.", status_code=status.HTTP_409_CONFLICT)
                self._validate_transition(exit_obj.status, ExitStatus.COMPLETED.value)
                old_status = exit_obj.status
                exit_obj.status = ExitStatus.COMPLETED.value

                from app.models.audit_log import create_audit_entry
                import json
                self.session.add(create_audit_entry(
                    action="EXIT_EFFECTIVE_DATE_DEACTIVATION",
                    company_id=exit_obj.company_id,
                    user_id=actor_user_id,
                    actor_id=str(actor_user_id) if actor_user_id else None,
                    entity_type="EmployeeExit",
                    entity_id=str(exit_uuid),
                    details="Employment access deactivated on or after the authorized effective date.",
                    metadata_json=json.dumps({"from_status": old_status, "to_status": ExitStatus.COMPLETED.value}),
                ))

            # 2. Deactivate and archive employee profile
            from sqlalchemy import update as sa_update
            from app.models.employee import Employee
            from app.models.manager import Manager
            from app.models.user import User

            now_utc = datetime.now(timezone.utc)
            employee_user_id = getattr(getattr(exit_obj, "employee", None), "user_id", None)
            employee_company_id = getattr(getattr(exit_obj, "employee", None), "company_id", exit_obj.company_id)
            await self.session.execute(
                sa_update(Employee)
                .where(Employee.id == exit_obj.employee_id)
                .values(
                    employment_status="EXITED",
                    status="ARCHIVED",
                    is_active=False,
                    deactivated_at=now_utc,
                )
            )

            # 3. Deactivate User credentials & revoke JWT Refresh Tokens
            if employee_user_id:
                await self.session.execute(
                    sa_update(User)
                    .where(User.id == employee_user_id)
                    .values(is_active=False, account_status="DEACTIVATED")
                )
                await self.session.execute(
                    sa_update(Manager)
                    .where(Manager.user_id == employee_user_id)
                    .values(status="ARCHIVED")
                )
                await self.auth_repo.revoke_all_user_refresh_tokens(employee_user_id)

            await self.session.commit()
            if employee_user_id:
                # DB deactivation is durable before cache/token revocation. An
                # idempotent retry repeats these external revocations safely.
                try:
                    await redis_client.revoke_user_tokens(employee_user_id)
                    if employee_company_id:
                        from app.middleware.auth import invalidate_auth_active_cache
                        await invalidate_auth_active_cache(employee_user_id, employee_company_id)
                except Exception as exc:
                    logger.exception("complete_exit: token cache revocation failed", exc_info=exc)
                    raise AppException(message="Account was deactivated, but session revocation could not be confirmed; retry the completion request.", status_code=status.HTTP_503_SERVICE_UNAVAILABLE) from exc
            logger.info("complete_exit: success | deactivated user_id=%s", employee_user_id)
            full_exit = await self.repo.get_exit_by_id(exit_uuid)
            return ExitResponse.model_validate(full_exit)

        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("complete_exit: db error", exc_info=exc)
            raise DatabaseException() from exc


async def get_exit_service(
    session: AsyncSession = Depends(get_db_session),
) -> ExitService:
    return ExitService(
        session=session,
        repo=ExitRepository(session),
        auth_repo=AuthRepository(session),
        employee_repo=EmployeeRepository(session),
    )
