"""Exit Management repository layer: direct database operations."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.exit import (
    EmployeeExit,
    KnowledgeTransfer,
    AssetReturn,
    ClearanceRequest,
    DepartmentalClearance,
    ExitInterview,
    FnfSettlement,
    ExitDocument,
)
from app.models.employee import Employee

logger = logging.getLogger(__name__)


class ExitRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def _active_filter(self):
        return EmployeeExit.is_deleted == False  # noqa: E712

    # ------------------------------------------------------------------
    # EmployeeExit CRUD
    # ------------------------------------------------------------------

    async def create_exit(self, **kwargs: Any) -> EmployeeExit:
        obj = EmployeeExit(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_exit_by_id(
        self,
        exit_uuid: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
        for_update: bool = False,
    ) -> EmployeeExit | None:
        filters = [EmployeeExit.id == exit_uuid, self._active_filter()]
        if company_id is not None:
            filters.append(EmployeeExit.company_id == company_id)

        stmt = (
            select(EmployeeExit)
            .where(and_(*filters))
            .options(
                selectinload(EmployeeExit.employee),
                selectinload(EmployeeExit.knowledge_transfers),
                selectinload(EmployeeExit.asset_returns),
                selectinload(EmployeeExit.clearances),
                selectinload(EmployeeExit.departmental_clearances),
                selectinload(EmployeeExit.exit_interviews),
                selectinload(EmployeeExit.fnf_settlements),
                selectinload(EmployeeExit.documents),
            )
        )
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    
    async def get_active_exit_by_employee_id(
        self,
        employee_uuid: uuid.UUID,
    ) -> EmployeeExit | None:
        from app.core.exit_state_machine import (
            ACTIVE_STATUSES,
        )
        from app.core.exceptions import ConflictException

        active_statuses = [
            item.value for item in ACTIVE_STATUSES
        ]

        result = await self.session.execute(
            select(EmployeeExit)
            .where(
                EmployeeExit.employee_id == employee_uuid,
                self._active_filter(),
                EmployeeExit.status.in_(active_statuses),
            )
            .order_by(EmployeeExit.created_at.desc())
            .limit(2)
        )

        rows = result.scalars().all()

        if len(rows) > 1:
            raise ConflictException(
                message=(
                    "Multiple active exit requests detected "
                    "for this employee. Authorized "
                    "reconciliation is required."
                )
            )

        return rows[0] if rows else None


    async def get_exit_by_employee_id_raw(self, employee_uuid: uuid.UUID) -> EmployeeExit | None:
        result = await self.session.execute(
            select(EmployeeExit)
            .where(and_(EmployeeExit.employee_id == employee_uuid, self._active_filter()))
            .order_by(EmployeeExit.created_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def list_exits(
        self,
        status: str | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
        company_id: Optional[uuid.UUID] = None,
        manager_id: Optional[uuid.UUID] = None,
    ) -> list[EmployeeExit]:
        stmt = select(EmployeeExit).where(self._active_filter()).options(
            selectinload(EmployeeExit.employee),
        )
        joined_employee = False

        if company_id is not None:
            stmt = stmt.where(EmployeeExit.company_id == company_id)
        if manager_id is not None:
            stmt = stmt.join(Employee, EmployeeExit.employee_id == Employee.id).where(
                Employee.manager_id == manager_id,
                Employee.company_id == company_id,
                Employee.is_deleted.is_(False),
            )
            joined_employee = True
        if status:
            stmt = stmt.where(EmployeeExit.status == status.upper())
        if search:
            pattern = f"%{search}%"
            if not joined_employee:
                stmt = stmt.join(Employee, EmployeeExit.employee_id == Employee.id)
            stmt = stmt.where(
                or_(
                    Employee.first_name.ilike(pattern),
                    Employee.last_name.ilike(pattern),
                    Employee.employee_id.ilike(pattern),
                    EmployeeExit.reason.ilike(pattern),
                )
            )

        stmt = stmt.order_by(EmployeeExit.created_at.desc()).limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count_exits(
        self,
        status: str | None = None,
        search: str | None = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> int:
        stmt = select(func.count()).select_from(EmployeeExit).where(self._active_filter())

        if company_id is not None:
            stmt = stmt.where(EmployeeExit.company_id == company_id)
        if status:
            stmt = stmt.where(EmployeeExit.status == status.upper())
        if search:
            pattern = f"%{search}%"
            stmt = stmt.join(Employee, EmployeeExit.employee_id == Employee.id).where(
                or_(
                    Employee.first_name.ilike(pattern),
                    Employee.last_name.ilike(pattern),
                    Employee.employee_id.ilike(pattern),
                    EmployeeExit.reason.ilike(pattern),
                )
            )

        result = await self.session.execute(stmt)
        return result.scalar_one()

 
    async def update_exit_status(
        self,
        exit_uuid: uuid.UUID,
        status: str,
        **kwargs: Any,
    ) -> None:
        import json

        from app.core.exceptions import AppException
        from app.core.exit_state_machine import (
            validate_transition,
        )
        from app.models.audit_log import create_audit_entry

        actor_user_id = kwargs.pop("actor_user_id", None)
        target_status = status.strip().upper()

        result = await self.session.execute(
            select(
                EmployeeExit.status,
                EmployeeExit.company_id,
            )
            .where(
                EmployeeExit.id == exit_uuid,
                self._active_filter(),
            )
            .with_for_update()
        )

        current = result.one_or_none()

        if current is None:
            raise AppException(
                message="Active exit record not found.",
                status_code=404,
            )

        current_status = current.status.upper()

        if current_status == target_status:
            return

        transition = validate_transition(
            current_status,
            target_status,
        )

        if not transition.allowed:
            raise AppException(
                message=(
                    transition.reason
                    or "Invalid exit status transition."
                ),
                status_code=409,
            )

        vals = dict(kwargs)
        vals["status"] = target_status

        await self.session.execute(
            update(EmployeeExit)
            .where(
                EmployeeExit.id == exit_uuid,
                self._active_filter(),
            )
            .values(**vals)
        )

        self.session.add(
            create_audit_entry(
                action="EXIT_STATUS_TRANSITION",
                company_id=current.company_id,
                user_id=actor_user_id,
                actor_id=(
                    str(actor_user_id)
                    if actor_user_id else None
                ),
                entity_type="EmployeeExit",
                entity_id=str(exit_uuid),
                metadata_json=json.dumps({
                    "from_status": current_status,
                    "to_status": target_status,
                }),
            )
        )

        await self.session.flush()


    async def soft_delete_exit(self, exit_uuid: uuid.UUID) -> None:
        await self.session.execute(
            update(EmployeeExit)
            .where(EmployeeExit.id == exit_uuid)
            .values(is_deleted=True, deleted_at=func.now())
        )

    # ------------------------------------------------------------------
    # Knowledge Transfer Repository methods
    # ------------------------------------------------------------------

    async def get_kt_by_exit_id(self, exit_uuid: uuid.UUID) -> KnowledgeTransfer | None:
        result = await self.session.execute(
            select(KnowledgeTransfer).where(KnowledgeTransfer.exit_id == exit_uuid)
        )
        return result.scalar_one_or_none()

    async def upsert_kt(self, exit_uuid: uuid.UUID, data: dict) -> KnowledgeTransfer:
        existing = await self.get_kt_by_exit_id(exit_uuid)
        if existing:
            for k, v in data.items():
                setattr(existing, k, v)
            return existing
        obj = KnowledgeTransfer(exit_id=exit_uuid, **data)
        self.session.add(obj)
        await self.session.flush()
        return obj

    # ------------------------------------------------------------------
    # Asset Return Repository methods
    # ------------------------------------------------------------------

    async def get_asset_returns_by_exit_id(self, exit_uuid: uuid.UUID) -> list[AssetReturn]:
        result = await self.session.execute(
            select(AssetReturn).where(AssetReturn.exit_id == exit_uuid)
        )
        return list(result.scalars().all())

    async def get_asset_return_by_name(self, exit_uuid: uuid.UUID, asset_name: str) -> AssetReturn | None:
        result = await self.session.execute(
            select(AssetReturn).where(
                and_(
                    AssetReturn.exit_id == exit_uuid,
                    func.lower(AssetReturn.asset_name) == asset_name.lower(),
                )
            )
        )
        return result.scalar_one_or_none()

    async def upsert_asset_return(self, exit_uuid: uuid.UUID, asset_name: str, data: dict) -> AssetReturn:
        existing = await self.get_asset_return_by_name(exit_uuid, asset_name)
        if existing:
            for k, v in data.items():
                setattr(existing, k, v)
            return existing
        obj = AssetReturn(exit_id=exit_uuid, asset_name=asset_name.strip(), **data)
        self.session.add(obj)
        await self.session.flush()
        return obj

    # ------------------------------------------------------------------
    # Clearance Repository methods
    # ------------------------------------------------------------------

    async def get_clearance_by_exit_id(self, exit_uuid: uuid.UUID) -> ClearanceRequest | None:
        result = await self.session.execute(
            select(ClearanceRequest).where(ClearanceRequest.exit_id == exit_uuid)
        )
        return result.scalar_one_or_none()

    async def upsert_clearance(self, exit_uuid: uuid.UUID, data: dict) -> ClearanceRequest:
        existing = await self.get_clearance_by_exit_id(exit_uuid)
        if existing:
            for k, v in data.items():
                setattr(existing, k, v)
            
            # Check overall clearance status
            all_cleared = (
                existing.it_clearance and
                existing.hr_clearance and
                existing.finance_clearance and
                existing.admin_clearance and
                existing.manager_clearance and
                existing.security_clearance
            )
            existing.overall_status = "CLEARED" if all_cleared else "PENDING"
            return existing

        obj = ClearanceRequest(exit_id=exit_uuid, **data)
        all_cleared = (
            obj.it_clearance and
            obj.hr_clearance and
            obj.finance_clearance and
            obj.admin_clearance and
            obj.manager_clearance and
            obj.security_clearance
        )
        obj.overall_status = "CLEARED" if all_cleared else "PENDING"
        self.session.add(obj)
        await self.session.flush()
        return obj

    # ------------------------------------------------------------------
    # Exit Interview Repository methods
    # ------------------------------------------------------------------

    async def get_interview_by_exit_id(self, exit_uuid: uuid.UUID) -> ExitInterview | None:
        result = await self.session.execute(
            select(ExitInterview).where(ExitInterview.exit_id == exit_uuid)
        )
        return result.scalar_one_or_none()

    async def upsert_exit_interview(self, exit_uuid: uuid.UUID, data: dict) -> ExitInterview:
        existing = await self.get_interview_by_exit_id(exit_uuid)
        if existing:
            for k, v in data.items():
                setattr(existing, k, v)
            return existing
        obj = ExitInterview(exit_id=exit_uuid, **data)
        self.session.add(obj)
        await self.session.flush()
        return obj

    # ------------------------------------------------------------------
    # FNF Settlement Repository methods
    # ------------------------------------------------------------------

    async def get_fnf_by_exit_id(self, exit_uuid: uuid.UUID) -> FnfSettlement | None:
        result = await self.session.execute(
            select(FnfSettlement).where(FnfSettlement.exit_id == exit_uuid).with_for_update()
        )
        return result.scalar_one_or_none()

    async def upsert_fnf(self, exit_uuid: uuid.UUID, data: dict) -> FnfSettlement:
        existing = await self.get_fnf_by_exit_id(exit_uuid)
        
        # Calculate net payable
        # ``last_salary`` is the historical monthly reference, not an additional
        # earning; only unpaid/pending salary belongs in this settlement.
        earnings = (
            Decimal(str(data.get("pending_salary", 0.0))) +
            Decimal(str(data.get("leave_encashment", 0.0))) +
            Decimal(str(data.get("gratuity", 0.0))) +
            Decimal(str(data.get("bonus", 0.0))) +
            Decimal(str(data.get("incentives", 0.0)))
        )
        deductions = (
            Decimal(str(data.get("recoveries", 0.0))) +
            Decimal(str(data.get("notice_recovery", 0.0))) +
            Decimal(str(data.get("asset_recovery", 0.0))) +
            Decimal(str(data.get("loan_recovery", 0.0))) +
            Decimal(str(data.get("other_deductions", 0.0)))
        )
        net_payable = earnings - deductions

        if existing:
            for k, v in data.items():
                setattr(existing, k, v)
            existing.net_payable_amount = net_payable
            return existing

        obj = FnfSettlement(exit_id=exit_uuid, net_payable_amount=net_payable, **data)
        self.session.add(obj)
        await self.session.flush()
        return obj

    # ------------------------------------------------------------------
    # Exit Document Repository methods
    # ------------------------------------------------------------------

    async def create_exit_document(self, **kwargs: Any) -> ExitDocument:
        obj = ExitDocument(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_documents_by_exit_id(self, exit_uuid: uuid.UUID) -> list[ExitDocument]:
        result = await self.session.execute(
            select(ExitDocument).where(ExitDocument.exit_id == exit_uuid)
        )
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Departmental Clearance Repository methods
    # ------------------------------------------------------------------

    async def get_departmental_clearances_by_exit_id(self, exit_uuid: uuid.UUID) -> list[DepartmentalClearance]:
        result = await self.session.execute(
            select(DepartmentalClearance).where(DepartmentalClearance.exit_id == exit_uuid)
        )
        return list(result.scalars().all())

    
    async def get_departmental_clearance(
        self,
        exit_uuid: uuid.UUID,
        department: str,
    ) -> DepartmentalClearance | None:
        from app.core.exceptions import ConflictException

        dept_upper = department.strip().upper()

        result = await self.session.execute(
            select(DepartmentalClearance)
            .where(
                DepartmentalClearance.exit_id == exit_uuid,
                func.upper(
                    DepartmentalClearance.department
                ) == dept_upper,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        rows = result.scalars().all()

        if len(rows) > 1:
            raise ConflictException(
                message=(
                    f"Duplicate clearance records found "
                    f"for department {dept_upper}."
                )
            )

        return rows[0] if rows else None


    async def upsert_departmental_clearance(self, exit_uuid: uuid.UUID, department: str, data: dict) -> DepartmentalClearance:
        existing = await self.get_departmental_clearance(exit_uuid, department)
        dept_upper = department.upper()
        if existing:
            for k, v in data.items():
                setattr(existing, k, v)
            return existing
        
        obj = DepartmentalClearance(exit_id=exit_uuid, department=dept_upper, **data)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def initialize_departmental_clearances(self, exit_uuid: uuid.UUID) -> list[DepartmentalClearance]:
        """Create pending clearance records for all required departments."""
        departments = DepartmentalClearance.get_required_departments()
        clearances = []
        for dept in departments:
            existing = await self.get_departmental_clearance(exit_uuid, dept)
            if not existing:
                obj = DepartmentalClearance(exit_id=exit_uuid, department=dept, status="PENDING")
                self.session.add(obj)
                clearances.append(obj)
        await self.session.flush()
        return clearances

    # ------------------------------------------------------------------
    # Dashboard Metrics
    # ------------------------------------------------------------------

    async def get_dashboard_metrics(
        self,
        company_id: Optional[uuid.UUID] = None,
    ) -> dict[str, int]:
        base_filters = [self._active_filter()]
        if company_id is not None:
            base_filters.append(EmployeeExit.company_id == company_id)

        # Count distinct exit requests per status - avoid double counting from joins
        p_resign = await self.session.execute(select(func.count(EmployeeExit.id)).where(and_(EmployeeExit.status == "SUBMITTED", *base_filters)))
        p_mgr = await self.session.execute(select(func.count(EmployeeExit.id)).where(and_(EmployeeExit.status == "PENDING_MANAGER_APPROVAL", *base_filters)))
        p_hr = await self.session.execute(select(func.count(EmployeeExit.id)).where(and_(EmployeeExit.status == "PENDING_HR_APPROVAL", *base_filters)))
        notice = await self.session.execute(select(func.count(EmployeeExit.id)).where(and_(EmployeeExit.status == "NOTICE_PERIOD", *base_filters)))
        
        # For joined metrics, use subqueries to count distinct exits
        p_kt = await self.session.execute(
            select(func.count(func.distinct(EmployeeExit.id))).select_from(EmployeeExit)
            .join(KnowledgeTransfer, EmployeeExit.id == KnowledgeTransfer.exit_id)
            .where(and_(KnowledgeTransfer.is_completed == False, *base_filters))  # noqa: E712
        )
        p_asset = await self.session.execute(
            select(func.count(func.distinct(EmployeeExit.id))).select_from(EmployeeExit)
            .join(AssetReturn, EmployeeExit.id == AssetReturn.exit_id)
            .where(and_(AssetReturn.return_status == "PENDING", *base_filters))
        )
        p_clearance = await self.session.execute(
            select(func.count(func.distinct(EmployeeExit.id))).select_from(EmployeeExit)
            .join(ClearanceRequest, EmployeeExit.id == ClearanceRequest.exit_id)
            .where(and_(ClearanceRequest.overall_status == "PENDING", *base_filters))
        )
        p_interview = await self.session.execute(
            select(func.count(EmployeeExit.id)).where(
                and_(EmployeeExit.status == "EXIT_INTERVIEW_PENDING", *base_filters)
            )
        )
        p_fnf = await self.session.execute(
            select(func.count(func.distinct(EmployeeExit.id))).select_from(EmployeeExit)
            .join(FnfSettlement, EmployeeExit.id == FnfSettlement.exit_id)
            .where(and_(FnfSettlement.payment_status == "PENDING", *base_filters))
        )
        completed = await self.session.execute(select(func.count(EmployeeExit.id)).where(and_(EmployeeExit.status == "COMPLETED", *base_filters)))

        return {
            "pending_resignations": p_resign.scalar() or 0,
            "pending_manager_approval": p_mgr.scalar() or 0,
            "pending_hr_approval": p_hr.scalar() or 0,
            "employees_in_notice_period": notice.scalar() or 0,
            "pending_knowledge_transfer": p_kt.scalar() or 0,
            "pending_asset_return": p_asset.scalar() or 0,
            "pending_no_dues": p_clearance.scalar() or 0,
            "pending_exit_interviews": p_interview.scalar() or 0,
            "pending_final_settlement": p_fnf.scalar() or 0,
            "completed_exits": completed.scalar() or 0,
        }
