"""Clearance-guarded FnF finalization, settlement PDFs and exit letters."""
from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exit_state_machine import ExitStatus, validate_transition
from app.models.asset import Asset
from app.models.employee import Employee
from app.models.employee_document import EmployeeDocument
from app.models.exit import AssetReturn, ClearanceRequest, DepartmentalClearance, EmployeeExit, ExitDocument, FnfSettlement
from app.models.payroll_models import FullAndFinalSettlement
from app.services.fnf_calculation_service import FnfCalculationService
from app.services.letter_service import LetterService

CLEARANCE_FIELDS = (
    "it_clearance", "hr_clearance", "finance_clearance",
    "admin_clearance", "manager_clearance", "security_clearance",
)


class FnFWorkflowService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.letters = LetterService(session)

    async def _exit(self, exit_id: uuid.UUID) -> EmployeeExit:
        exit_obj = await self.session.get(EmployeeExit, exit_id)
        if exit_obj is None or exit_obj.is_deleted:
            raise ValueError("Exit request not found.")
        return exit_obj

    def _validate_exit_transition(self, current_status: str, new_status: str) -> None:
        """Validate exit status transition using centralized state machine."""
        result = validate_transition(current_status, new_status)
        if not result.allowed:
            raise ValueError(result.reason or f"Invalid status transition from {current_status} to {new_status}")

    async def clearance_status(self, exit_id: uuid.UUID) -> dict[str, Any]:
        exit_obj = await self._exit(exit_id)
        returns = (await self.session.execute(select(AssetReturn).where(
            AssetReturn.exit_id == exit_id
        ))).scalars().all()
        outstanding_assets = (await self.session.execute(select(Asset).where(
            Asset.employee_id == exit_obj.employee_id,
            Asset.company_id == exit_obj.company_id,
            Asset.is_deleted.is_(False),
        ))).scalars().all()
        returned = sum(1 for item in returns if item.return_status in {"RETURNED", "NOT_APPLICABLE"})
        if outstanding_assets:
            asset_percentage = 0.0
        elif returns:
            asset_percentage = round(returned * 100 / len(returns), 2)
        else:
            asset_percentage = 100.0
        
        # Check new auditable departmental clearances
        dept_clearances = (await self.session.execute(select(DepartmentalClearance).where(
            DepartmentalClearance.exit_id == exit_id
        ))).scalars().all()
        
        required_departments = {
            str(dept).strip().upper()
            for dept in DepartmentalClearance.get_required_departments()
        }
        statuses_by_department: dict[str, list[str]] = {}
        for dc in dept_clearances:
            dept = str(dc.department or "").strip().upper()
            if dept in required_departments:
                statuses_by_department.setdefault(dept, []).append(
                    str(dc.status or "").strip().upper()
                )
        completed_departments = sum(
            1 for dept in required_departments
            if len(statuses_by_department.get(dept, [])) == 1
            and statuses_by_department[dept][0] in {"APPROVED", "NOT_APPLICABLE"}
        )
        department_percentage = (
            round(completed_departments * 100 / len(required_departments), 2)
            if required_departments else 100.0
        )
        
        # Also check legacy for backward compatibility
        clearance = (await self.session.execute(select(ClearanceRequest).where(
            ClearanceRequest.exit_id == exit_id
        ))).scalars().first()
        legacy_completed = sum(1 for field in CLEARANCE_FIELDS if clearance and getattr(clearance, field))
        legacy_percentage = round(legacy_completed * 100 / len(CLEARANCE_FIELDS), 2)
        
        # Use new system if available, fallback to legacy
        use_new = len(dept_clearances) > 0
        final_department_percentage = department_percentage if use_new else legacy_percentage
        final_completed = completed_departments if use_new else legacy_completed
        final_total = len(required_departments) if use_new else len(CLEARANCE_FIELDS)
        
        return {
            "exit_id": str(exit_id), "asset_clearance_percentage": asset_percentage,
            "department_clearance_percentage": final_department_percentage,
            "asset_returns_completed": returned, "asset_returns_total": len(returns),
            "outstanding_asset_ids": [str(asset.id) for asset in outstanding_assets],
            "departments_completed": final_completed, "departments_total": final_total,
            "clearance_complete": asset_percentage == 100.0 and final_department_percentage == 100.0,
            "departmental_details": [
                {"department": dc.department, "status": dc.status, "approver_id": str(dc.approver_id) if dc.approver_id else None, "actioned_at": dc.actioned_at.isoformat() if dc.actioned_at else None}
                for dc in dept_clearances
            ] if use_new else None,
        }

    async def assert_clearances(self, exit_id: uuid.UUID) -> dict[str, Any]:
        status = await self.clearance_status(exit_id)
        if not status["clearance_complete"]:
            raise ValueError(
                "FnF requires 100% asset and department clearance: "
                f"assets={status['asset_clearance_percentage']}%, departments={status['department_clearance_percentage']}%."
            )
        return status

    async def finalize_exit_fnf(self, exit_id: uuid.UUID, *, actor_id: uuid.UUID, actor_role: str | None = None) -> FnfSettlement:
        """Reject the retired standalone legacy FnF finalization path."""
        raise ValueError("Legacy FnF finalization is disabled; use the linked Payroll V2 settlement workflow.")
        # Legacy implementation retained below only as historical context.
        from app.services.payroll.state_machine import FnFStateMachine

        exit_obj = await self._exit(exit_id)
        clearance = await self.assert_clearances(exit_id)
        fnf = (await self.session.execute(select(FnfSettlement).where(
            FnfSettlement.exit_id == exit_id
        ))).scalars().first()
        if fnf is None:
            raise ValueError("FnF settlement must be calculated and approved before finalization.")
        FnFStateMachine.assert_transition(fnf.status, "FINALIZED", context="finalize_exit_fnf")
        preview = await FnfCalculationService(self.session).calculate_fnf_preview(exit_id)
        for field in (
            "last_salary", "pending_salary", "leave_encashment", "gratuity", "bonus",
            "incentives", "recoveries", "notice_recovery", "asset_recovery", "loan_recovery",
            "other_deductions", "net_payable_amount",
        ):
            setattr(fnf, field, Decimal(str(preview[field])))
        fnf.settlement_breakup = {**preview, "clearance": clearance}
        fnf.status = "FINALIZED"
        exit_obj.fnf_status = "FINALIZED"
        exit_obj.notice_period_days_required = preview["required_notice_days"]
        exit_obj.notice_period_days_served = preview["actual_notice_days"]
        exit_obj.notice_shortfall_days = preview["notice_shortfall_days"]
        exit_obj.notice_waived = preview["notice_waived"]
        exit_obj.notice_buyout = preview["notice_buyout"]
        # Validate and update exit status
        self._validate_exit_transition(exit_obj.status, ExitStatus.FNF_FINALIZED.value)
        exit_obj.status = ExitStatus.FNF_FINALIZED.value
        await self.session.commit()
        return fnf

    async def _generate_settlement_sheet(
        self, *, exit_obj: EmployeeExit, employee: Employee, actor_id: uuid.UUID,
        breakup: dict[str, Any], settlement_id: uuid.UUID,
    ) -> EmployeeDocument:
        lines = [
            "FULL AND FINAL SETTLEMENT SHEET", f"Settlement ID: {settlement_id}",
            f"Employee: {employee.first_name} {employee.last_name} ({employee.employee_id})",
            f"Last working date: {exit_obj.last_working_date.isoformat()}", "",
        ]
        for key in (
            "pending_salary", "arrears", "leave_encashment", "gratuity", "bonus", "incentives",
            "notice_recovery", "loan_recovery", "asset_recovery", "other_deductions", "net_payable_amount",
        ):
            value = breakup.get(key, 0)
            if key == "net_payable_amount" and "net_payable_paise" in breakup:
                value = Decimal(str(breakup["net_payable_paise"])) / Decimal("100")
            lines.append(f"{key.replace('_', ' ').title()}: INR {value}")
        lines.extend(["", "Clearance: 100% assets and all departments", f"Generated at: {datetime.now(timezone.utc).isoformat()}"])
        pdf = self.letters.render_pdf("Full and Final Settlement Sheet", "\n".join(lines))
        doc = await self.letters.save_employee_pdf(
            employee=employee, title="Full and Final Settlement Sheet", document_type="FNF_SETTLEMENT_SHEET",
            pdf_bytes=pdf, actor_id=actor_id, description=f"Settlement sheet for exit {exit_obj.id}", commit=False,
        )
        doc.document_hash = hashlib.sha256(pdf).hexdigest()
        return doc

    async def _generate_exit_letters(
        self, exit_obj: EmployeeExit, employee: Employee, actor_id: uuid.UUID,
        created_paths: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Reuse only documents explicitly linked to this exit."""
        if employee.id != exit_obj.employee_id or employee.company_id != exit_obj.company_id:
            raise ValueError("Exit letter employee or tenant mismatch.")

        from app.services.storage_service import DOCUMENTS_DIR_ABSOLUTE

        generated: list[dict[str, Any]] = []
        root = os.path.realpath(DOCUMENTS_DIR_ABSOLUTE)
        for letter_type in ("RELIEVING", "EXPERIENCE"):
            document_type = f"{letter_type}_LETTER"
            aliases = (letter_type, document_type)
            links = (await self.session.execute(
                select(ExitDocument).where(
                    ExitDocument.exit_id == exit_obj.id,
                    ExitDocument.document_type.in_(aliases),
                )
            )).scalars().all()

            if len(links) > 1:
                raise ValueError(f"Duplicate {document_type} links require reconciliation.")

            if links:
                path = links[0].file_path
                if not path or os.path.commonpath([root, os.path.realpath(path)]) != root or not os.path.isfile(path):
                    raise ValueError(f"Linked {document_type} file is unavailable or invalid.")
                other_links = (await self.session.execute(
                    select(ExitDocument.id).where(
                        ExitDocument.file_path == path,
                        ExitDocument.exit_id != exit_obj.id,
                    ).limit(1)
                )).scalars().all()
                if other_links:
                    raise ValueError(f"{document_type} is shared by multiple exits; reconciliation required.")
                docs = (await self.session.execute(
                    select(EmployeeDocument).where(
                        EmployeeDocument.employee_id == employee.id,
                        EmployeeDocument.document_type.in_(aliases),
                        EmployeeDocument.file_path == path,
                        EmployeeDocument.is_deleted.is_(False),
                    )
                )).scalars().all()
                if len(docs) != 1:
                    raise ValueError(f"Linked {document_type} employee document cannot be verified.")
                doc = docs[0]
            else:
                # Do not render a historical exit using a newer employment's joining date.
                if employee.joining_date and employee.joining_date > exit_obj.last_working_date:
                    raise ValueError("Historical exit letter requires verified employment history.")
                result = await self.letters.generate_letter(
                    letter_type, employee.id, company_id=employee.company_id,
                    fields={"last_working_day": exit_obj.last_working_date.isoformat()},
                    actor_id=actor_id, save=True, commit=False,
                )
                doc = await self.session.get(EmployeeDocument, uuid.UUID(result["document_id"]))
                if doc is not None and doc.file_path and created_paths is not None:
                    created_paths.append(doc.file_path)
                if (
                    doc is None or doc.employee_id != employee.id or doc.is_deleted
                    or doc.document_type not in aliases or not doc.file_path
                ):
                    raise ValueError(f"Generated {document_type} could not be verified.")
                self.session.add(ExitDocument(
                    exit_id=exit_obj.id, document_type=document_type, file_path=doc.file_path,
                ))
            generated.append({
                "document_type": document_type, "document_id": str(doc.id), "file_path": doc.file_path,
            })
        await self.session.flush()
        return generated

    async def settle_exit_fnf(self, exit_id: uuid.UUID, *, actor_id: uuid.UUID) -> FnfSettlement:
        raise ValueError("Legacy FnF settlement is disabled; use the linked Payroll V2 settlement workflow.")
        # Legacy implementation retained below only as historical context.
        exit_obj = await self._exit(exit_id)
        fnf = (await self.session.execute(select(FnfSettlement).where(
            FnfSettlement.exit_id == exit_id
        ))).scalars().first()
        if fnf is None:
            raise ValueError("FnF settlement not found; calculate and finalize it first.")
        if fnf.status != "SETTLED":
            if fnf.status != "FINALIZED":
                raise ValueError("FnF must be FINALIZED before it can be SETTLED.")
            if fnf.payment_status != "PAID":
                raise ValueError("FnF payment must be marked PAID before settlement.")
            await self.assert_clearances(exit_id)
        employee = await self.session.get(Employee, exit_obj.employee_id)
        created_paths: list[str] = []
        try:
            if not fnf.statement_path:
                sheet = await self._generate_settlement_sheet(
                    exit_obj=exit_obj, employee=employee, actor_id=actor_id,
                    breakup=fnf.settlement_breakup or {}, settlement_id=fnf.id,
                )
                fnf.statement_path, fnf.statement_hash = sheet.file_path, sheet.document_hash
                created_paths.append(sheet.file_path)
            fnf.generated_letters_json = await self._generate_exit_letters(
                exit_obj, employee, actor_id, created_paths=created_paths,
            )
            fnf.status = "SETTLED"
            fnf.settled_at = datetime.now(timezone.utc)
            exit_obj.fnf_status = "SETTLED"
            # Validate and update exit status
            if exit_obj.status != ExitStatus.SETTLED.value:
                self._validate_exit_transition(exit_obj.status, ExitStatus.SETTLED.value)
            exit_obj.status = ExitStatus.SETTLED.value
            employee.status = "EXITED"
            employee.is_active = False
            await self.session.commit()
            return fnf
        except Exception:
            await self.session.rollback()
            for path in set(created_paths):
                try:
                    os.remove(path)
                except OSError:
                    pass
            raise

    async def settle_payroll_fnf(
        self, fnf_id: uuid.UUID, *, actor_id: uuid.UUID, actor_role: str | None = None,
    ) -> FullAndFinalSettlement:
        """Close the explicitly linked, paid Payroll V2 settlement."""
        created_paths: list[str] = []
        try:
            settlement = (await self.session.execute(
                select(FullAndFinalSettlement)
                .where(FullAndFinalSettlement.id == fnf_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if settlement is None:
                raise ValueError("Payroll FnF settlement not found.")
            old_status = settlement.status
            if old_status not in {"SETTLED", "FINALIZED", "PAYMENT_PENDING", "PAID"}:
                raise ValueError("Payroll FnF must be FINALIZED/PAID before settlement.")
            if str(settlement.payment_status or "").upper() != "PAID":
                raise ValueError("Payroll FnF payment must be confirmed PAID before closing settlement.")
            if settlement.exit_id is None:
                raise ValueError("Payroll FnF has no explicit exit link; authorized reconciliation is required.")

            exit_obj = (await self.session.execute(
                select(EmployeeExit).where(
                    EmployeeExit.id == settlement.exit_id,
                    EmployeeExit.employee_id == settlement.employee_id,
                    EmployeeExit.company_id == settlement.company_id,
                    EmployeeExit.is_deleted.is_(False),
                ).with_for_update().execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if exit_obj is None:
                raise ValueError("Linked exit does not match settlement employee or tenant.")

            employee = (await self.session.execute(
                select(Employee).where(
                    Employee.id == settlement.employee_id,
                    Employee.company_id == settlement.company_id,
                    Employee.is_deleted.is_(False),
                ).execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if employee is None:
                raise ValueError("Settlement employee not found in the current tenant.")

            if old_status != "SETTLED":
                from app.services.payroll.state_machine import FnFStateMachine
                FnFStateMachine.assert_transition(old_status, "SETTLED", context="settle_payroll_fnf")
                await self.assert_clearances(exit_obj.id)
            if exit_obj.status not in {ExitStatus.SETTLED.value, ExitStatus.COMPLETED.value}:
                self._validate_exit_transition(exit_obj.status, ExitStatus.SETTLED.value)

            if not settlement.statement_path:
                breakup = dict(settlement.settlement_breakup or {})
                breakup["net_payable_paise"] = settlement.net_payable_paise
                sheet = await self._generate_settlement_sheet(
                    exit_obj=exit_obj, employee=employee, actor_id=actor_id,
                    breakup=breakup, settlement_id=settlement.id,
                )
                settlement.statement_path = sheet.file_path
                settlement.settlement_sheet_hash = sheet.document_hash
                created_paths.append(sheet.file_path)

            settlement.generated_letters_json = await self._generate_exit_letters(
                exit_obj, employee, actor_id, created_paths=created_paths,
            )

            if old_status != "SETTLED":
                settlement.status = "SETTLED"
                settlement.settled_at = datetime.now(timezone.utc)

            if exit_obj.status not in {ExitStatus.SETTLED.value, ExitStatus.COMPLETED.value}:
                old_exit_status = exit_obj.status
                exit_obj.status = ExitStatus.SETTLED.value
                from app.services.payroll.attendance_integration_service import _table_available
                if await _table_available(self.session, "audit_logs"):
                    from app.models.audit_log import create_audit_entry
                    import json
                    self.session.add(create_audit_entry(
                        action="EXIT_STATUS_TRANSITION",
                        company_id=exit_obj.company_id,
                        user_id=actor_id,
                        actor_id=str(actor_id),
                        entity_type="EmployeeExit",
                        entity_id=str(exit_obj.id),
                        details="Payroll V2 settlement closed after payment reconciliation.",
                        metadata_json=json.dumps({"from_status": old_exit_status, "to_status": ExitStatus.SETTLED.value}),
                    ))

            exit_obj.fnf_status = "SETTLED"
            from app.services.payroll.full_and_final_service import FullAndFinalService
            await FullAndFinalService.sync_exit_projection(self.session, settlement)
            if old_status != "SETTLED":
                from app.services.payroll.audit_service import PayrollAuditService
                await PayrollAuditService.log_event(
                    session=self.session, entity_type="FullAndFinalSettlement", entity_id=settlement.id,
                    action="SETTLE", company_id=settlement.company_id, actor_id=actor_id, actor_role=actor_role,
                    before_status=old_status, after_status="SETTLED", reason="Settlement paid; clearance and document workflow completed",
                )
            await self.session.commit()
            return settlement
        except Exception:
            await self.session.rollback()
            for path in set(created_paths):
                try:
                    os.remove(path)
                except OSError:
                    pass
            raise


__all__ = ["FnFWorkflowService", "CLEARANCE_FIELDS"]
