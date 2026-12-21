"""Service for Employee Payroll Dashboard and Sensitive Bank Details Access."""

from __future__ import annotations

import logging
import re
import uuid
from datetime import date, datetime, timezone
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.employee_bank_account import EmployeeBankAccount
from app.models.payroll import (
    EmployeeInvestmentDeclaration,
    PayrollAuditLog,
    Payslip,
    SalaryStructure,
    StatutoryComplianceConfig,
)
from app.models.payroll_models import Compensation
from app.services.payroll.audit_service import PayrollAuditService
from app.services.payroll.money import as_decimal, paise_to_rupees, rupees_to_paise
from app.services.payroll.payslip_service import PayslipService

logger = logging.getLogger(__name__)

_PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
_ESIC_RE = re.compile(r"^[0-9]{10}([0-9]{7})?$")
_ALLOWED_EMP_PAYMENT_MODES = ("NEFT", "RTGS", "IMPS", "CHEQUE", "CASH")


def _mask_pan(pan: Optional[str]) -> str:
    if not pan:
        return ""
    clean = str(pan).strip().upper()
    if len(clean) < 6:
        return "****"
    return ("*" * (len(clean) - 4)) + clean[-4:]


def _mask_digits_tail(val: Optional[str]) -> str:
    if not val:
        return ""
    clean = str(val).strip()
    if len(clean) <= 4:
        return clean
    return ("*" * min(8, len(clean) - 4)) + clean[-4:]


def _format_inr(paise: int) -> str:
    rupees = paise_to_rupees(paise)
    return f"₹{rupees:,.2f}"


def _mask_account_number(acc: Optional[str]) -> str:
    if not acc:
        return "Not configured"
    clean = str(acc).strip()
    if len(clean) <= 4:
        return clean
    return ("•" * min(8, len(clean) - 4)) + clean[-4:]


class EmployeePayrollService:
    """Employee portal dashboard and sensitive data reveal."""

    @classmethod
    async def get_dashboard(
        cls, session: AsyncSession, employee_id: uuid.UUID, company_id: Optional[uuid.UUID] = None
    ) -> dict[str, Any]:
        emp_stmt = select(Employee).where(Employee.id == employee_id)
        if company_id is not None:
            emp_stmt = emp_stmt.where(Employee.company_id == company_id)
        emp = (await session.execute(emp_stmt)).scalar_one_or_none()
        if not emp:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found.")

        # Current active compensation (never invent synthetic salary defaults)
        comp_stmt = select(Compensation).where(
            Compensation.employee_id == employee_id, Compensation.status == "ACTIVE"
        )
        comp = (await session.execute(comp_stmt)).scalar_one_or_none()
        ctc_paise = int(comp.ctc_annual_paise) if comp and comp.ctc_annual_paise is not None else 0

        # Recent payslips scoped to this employee (and company if present)
        ps_stmt = select(Payslip).where(Payslip.employee_id == employee_id)
        if emp.company_id is not None:
            ps_stmt = ps_stmt.where(Payslip.company_id == emp.company_id)
        ps_stmt = ps_stmt.order_by(desc(Payslip.period_year), desc(Payslip.period_month)).limit(6)
        payslips = (await session.execute(ps_stmt)).scalars().all()
        recent = [
            {
                "id": str(p.id),
                "run_id": str(p.payroll_run_id),
                "runId": str(p.payroll_run_id),
                "payslip_number": p.payslip_number,
                "period": f"{p.period_month:02d}/{p.period_year}",
                "periodName": f"{p.period_month:02d}/{p.period_year}",
                "gross_earnings": float(p.gross_earnings or 0),
                "total_deductions": float(p.total_deductions or 0),
                "net_pay": float(p.net_pay or 0),
                "net_pay_paise": rupees_to_paise(p.net_pay or 0),
                "status": p.payment_status or "PENDING",
                "pdf_path": p.pdf_path,
            }
            for p in payslips
        ]
        latest_ps = payslips[0] if payslips else None
        latest_net = recent[0]["net_pay_paise"] if recent else 0

        latest_payslip_obj = None
        if latest_ps:
            gross_p = rupees_to_paise(latest_ps.gross_earnings or 0)
            ded_p = rupees_to_paise(latest_ps.total_deductions or 0)
            net_p = rupees_to_paise(latest_ps.net_pay or 0)
            latest_payslip_obj = {
                "runId": str(latest_ps.payroll_run_id),
                "periodName": f"{latest_ps.period_month:02d}/{latest_ps.period_year}",
                "payDate": latest_ps.payment_date.isoformat() if latest_ps.payment_date else None,
                "grossFormatted": _format_inr(gross_p),
                "deductionsFormatted": _format_inr(ded_p),
                "netPayFormatted": _format_inr(net_p),
                "netPayPaise": net_p,
                "status": latest_ps.payment_status or "PENDING",
                "downloadUrl": f"/api/v2/payroll/my-payslips/{latest_ps.payroll_run_id}/download",
            }

        ytd = await PayslipService.get_ytd_summary(session, employee_id, company_id=emp.company_id)
        totals = ytd.get("totals") or {}
        ytd_gross_p = int(totals.get("gross_earnings_paise") or 0)
        ytd_ded_p = int(totals.get("total_deductions_paise") or 0)
        ytd_net_p = int(totals.get("net_pay_paise") or 0)
        ytd_pf_p = int(totals.get("employee_pf_paise") or 0)
        ytd_tds_p = int(totals.get("tds_paise") or 0)

        today = date.today()
        fy_start = today.year if today.month >= 4 else today.year - 1
        fy_label = f"{fy_start}-{fy_start + 1}"
        decl = (
            await session.execute(
                select(EmployeeInvestmentDeclaration).where(
                    EmployeeInvestmentDeclaration.employee_id == employee_id,
                    EmployeeInvestmentDeclaration.financial_year == fy_label,
                )
            )
        ).scalar_one_or_none()
        cfg = (
            await session.execute(
                select(StatutoryComplianceConfig).where(
                    StatutoryComplianceConfig.company_id == emp.company_id,
                    StatutoryComplianceConfig.is_active == True,  # noqa: E712
                )
            )
        ).scalars().first()
        regime = (
            (decl.tax_regime if decl and decl.tax_regime else None)
            or (cfg.default_tax_regime if cfg and cfg.default_tax_regime else None)
            or "NEW"
        ).upper()
        declared_ex_paise = 0
        if decl:
            total_decl = (
                as_decimal(decl.section_80c or 0)
                + as_decimal(decl.section_80d or 0)
                + as_decimal(decl.section_80ccd1b_nps or 0)
                + as_decimal(decl.home_loan_interest_24b or 0)
                + as_decimal(decl.section_80g or 0)
                + as_decimal(decl.hra_claimed or 0)
                + as_decimal(decl.lta_claimed or 0)
                + as_decimal(decl.other_deductions or 0)
            )
            declared_ex_paise = rupees_to_paise(total_decl)

        bank_acc = (
            await session.execute(
                select(EmployeeBankAccount).where(
                    EmployeeBankAccount.employee_id == employee_id,
                    EmployeeBankAccount.is_primary == True,  # noqa: E712
                )
            )
        ).scalars().first()
        bank_name = (bank_acc.bank_name if bank_acc else None) or getattr(emp, "bank_name", None) or "Not configured"
        raw_acc_num = (bank_acc.account_number if bank_acc else None) or getattr(emp, "bank_account_number", None)
        ifsc = (bank_acc.ifsc_code if bank_acc else None) or getattr(emp, "bank_ifsc", None) or "—"
        holder = (bank_acc.account_holder_name if bank_acc else None) or f"{emp.first_name} {emp.last_name}".strip()

        return {
            "employee_id": str(employee_id),
            "employeeId": str(employee_id),
            "employeeCode": emp.employee_id or str(employee_id),
            "employeeName": f"{emp.first_name} {emp.last_name}".strip(),
            "department": emp.department or "General",
            "designation": emp.designation or "Employee",
            "current_ctc_annual_paise": ctc_paise,
            "latest_net_pay_paise": latest_net,
            "recent_payslips": recent,
            "pending_reimbursements_count": 0,
            "tax_regime": regime,
            "latestPayslip": latest_payslip_obj,
            "ytdSummary": {
                "financialYear": ytd.get("financial_year", fy_label),
                "totalGrossPaise": ytd_gross_p,
                "totalDeductionsPaise": ytd_ded_p,
                "totalNetPaise": ytd_net_p,
                "totalPfPaise": ytd_pf_p,
                "totalTdsPaise": ytd_tds_p,
                "grossFormatted": _format_inr(ytd_gross_p),
                "deductionsFormatted": _format_inr(ytd_ded_p),
                "netFormatted": _format_inr(ytd_net_p),
            },
            "taxOverview": {
                "taxRegime": "OLD" if regime == "OLD" else "NEW",
                "declaredExemptionsPaise": declared_ex_paise,
                "projectedAnnualTaxPaise": ytd_tds_p,
                "taxDeductedSoFarPaise": ytd_tds_p,
                "remainingTaxPaise": 0,
                "annualTaxFormatted": _format_inr(ytd_tds_p),
                "taxDeductedFormatted": _format_inr(ytd_tds_p),
            },
            "bankDetails": {
                "bankName": bank_name,
                "accountNumberMasked": _mask_account_number(raw_acc_num),
                "ifscCode": ifsc,
                "accountHolderName": holder,
            },
        }

    @classmethod
    async def reveal_bank_account(
        cls,
        session: AsyncSession,
        employee_id: uuid.UUID,
        reason: str,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> dict[str, Any]:
        emp_stmt = select(Employee).where(Employee.id == employee_id)
        if company_id is not None:
            emp_stmt = emp_stmt.where(Employee.company_id == company_id)
        emp = (await session.execute(emp_stmt)).scalar_one_or_none()
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found.")

        # Log sensitive data access in audit logs
        await PayrollAuditService.log_event(
            session=session,
            entity_type="EmployeeBankAccount",
            entity_id=employee_id,
            action="REVEAL_BANK_ACCOUNT",
            company_id=company_id or emp.company_id,
            actor_id=user_id,
            actor_role=user_role,
            reason=reason,
            extra_data={"target_employee_id": str(employee_id), "reason": reason},
        )
        await session.commit()

        # Resolve unmasked bank account from EmployeeBankAccount or Employee (no hardcoded dummy numbers)
        bank_acc = (
            await session.execute(
                select(EmployeeBankAccount).where(
                    EmployeeBankAccount.employee_id == employee_id,
                    EmployeeBankAccount.is_primary == True,  # noqa: E712
                )
            )
        ).scalars().first()
        acc_num = (bank_acc.account_number if bank_acc else None) or getattr(emp, "bank_account_number", None) or ""
        ifsc = (bank_acc.ifsc_code if bank_acc else None) or getattr(emp, "bank_ifsc", None) or ""
        bank_name = (bank_acc.bank_name if bank_acc else None) or getattr(emp, "bank_name", None) or ""
        holder_name = (bank_acc.account_holder_name if bank_acc else None) or f"{emp.first_name} {emp.last_name}".strip()

        return {
            "employee_id": str(employee_id),
            "employeeId": str(employee_id),
            "bank_name": bank_name,
            "account_number": acc_num,
            "accountNumber": acc_num,
            "ifsc_code": ifsc,
            "ifscCode": ifsc,
            "account_holder_name": holder_name,
            "autoHideSeconds": 30,
        }

    @classmethod
    def _serialize_employee_master(
        cls,
        emp: Employee,
        bank_acc: Optional[EmployeeBankAccount],
        comp: Optional[Compensation],
        sal: Optional[SalaryStructure],
    ) -> dict[str, Any]:
        meta = dict(getattr(emp, "role_metadata", None) or {})
        pm = dict(meta.get("payroll_master") or {})
        acc_num = bank_acc.account_number if bank_acc else None
        ifsc = bank_acc.ifsc_code if bank_acc else None
        holder = (bank_acc.account_holder_name if bank_acc else None) or f"{emp.first_name} {emp.last_name}".strip()
        raw_pan = getattr(emp, "pan_number", None)
        raw_uan = getattr(emp, "uan_number", None)
        raw_esic = getattr(emp, "esi_number", None) or getattr(emp, "esic_number", None)
        status_upper = str(getattr(emp, "status", "") or "").upper()
        emp_status_upper = str(getattr(emp, "employment_status", "") or "").upper()
        default_eligible = (
            bool(getattr(emp, "is_active", True))
            and not bool(getattr(emp, "is_deleted", False))
            and status_upper not in ("DISABLED", "INACTIVE", "DEACTIVATED", "ARCHIVED", "TERMINATED", "EXITED", "DELETED", "INVITED", "PENDING_INVITE", "EXPIRED")
            and emp_status_upper not in ("EXITED", "TERMINATED")
        )
        payroll_eligible = bool(pm.get("payroll_eligible", default_eligible)) and default_eligible
        return {
            "employee_id": str(emp.id),
            "employee_code": emp.employee_id,
            "employee_name": f"{emp.first_name} {emp.last_name}".strip(),
            "company_id": str(emp.company_id) if emp.company_id else None,
            "status": emp.status,
            "employment_status": emp.employment_status,
            "payroll_eligible": payroll_eligible,
            "payment_mode": pm.get("payment_mode") or "NEFT",
            "applicable_pt_state": pm.get("applicable_pt_state") or getattr(emp, "state_code", None) or "",
            "bank_account": {
                "bank_account_holder_name": holder if bank_acc else None,
                "bank_account_number_masked": _mask_account_number(acc_num) if acc_num else None,
                "has_bank_account": bool(acc_num),
                "bank_name": bank_acc.bank_name if bank_acc else None,
                "ifsc_code": ifsc,
                "bank_branch": bank_acc.branch if bank_acc else None,
                "account_type": bank_acc.account_type if bank_acc else "SAVINGS",
                "verified": bool(pm.get("bank_verified", False)),
            },
            "statutory_identifiers": {
                "pan_masked": _mask_pan(raw_pan) if raw_pan else None,
                "has_pan": bool(raw_pan),
                "uan_masked": _mask_digits_tail(raw_uan) if raw_uan else None,
                "has_uan": bool(raw_uan),
                "esic_masked": _mask_digits_tail(raw_esic) if raw_esic else None,
                "has_esic": bool(raw_esic),
            },
            "compensation_summary": {
                "compensation_id": str(comp.id) if comp else None,
                "salary_structure_id": str(sal.id) if sal else None,
                "annual_ctc_paise": int(comp.ctc_annual_paise) if comp else (rupees_to_paise(sal.annual_ctc) if sal else 0),
                "effective_date": comp.effective_date.isoformat() if comp else (sal.effective_from.isoformat() if sal else None),
            },
        }

    @classmethod
    async def get_employee_master(
        cls,
        session: AsyncSession,
        *,
        employee_id: uuid.UUID,
        company_id: uuid.UUID,
    ) -> dict[str, Any]:
        emp = (
            await session.execute(
                select(Employee).where(
                    Employee.id == employee_id,
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found.")
        bank_acc = (
            await session.execute(
                select(EmployeeBankAccount)
                .where(EmployeeBankAccount.employee_id == employee_id)
                .order_by(EmployeeBankAccount.is_primary.desc(), EmployeeBankAccount.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        comp = (
            await session.execute(
                select(Compensation)
                .where(Compensation.employee_id == employee_id, Compensation.company_id == company_id, Compensation.status == "ACTIVE")
                .order_by(Compensation.effective_date.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        sal = (
            await session.execute(
                select(SalaryStructure)
                .where(SalaryStructure.employee_id == employee_id, SalaryStructure.company_id == company_id, SalaryStructure.is_active == True)  # noqa: E712
                .order_by(SalaryStructure.effective_from.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return cls._serialize_employee_master(emp, bank_acc, comp, sal)

    @classmethod
    async def update_employee_master(
        cls,
        session: AsyncSession,
        *,
        employee_id: uuid.UUID,
        company_id: uuid.UUID,
        payload: dict[str, Any],
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
    ) -> dict[str, Any]:
        emp = (
            await session.execute(
                select(Employee).where(
                    Employee.id == employee_id,
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found.")

        changed_fields: list[str] = []
        meta = dict(getattr(emp, "role_metadata", None) or {})
        pm = dict(meta.get("payroll_master") or {})

        if "pan" in payload or "pan_number" in payload:
            pan_raw = payload.get("pan") if "pan" in payload else payload.get("pan_number")
            if pan_raw is not None and str(pan_raw).strip():
                pan_clean = str(pan_raw).strip().upper()
                if not _PAN_RE.match(pan_clean):
                    raise HTTPException(status_code=422, detail="Invalid PAN format (expected 10 chars e.g. ABCDE1234F).")
                emp.pan_number = pan_clean
                changed_fields.append("pan_number")

        if "uan" in payload or "uan_number" in payload:
            uan_raw = payload.get("uan") if "uan" in payload else payload.get("uan_number")
            if uan_raw is not None and str(uan_raw).strip():
                uan_clean = str(uan_raw).strip()
                ok_uan, err_uan = Employee.validate_uan_format(uan_clean)
                if not ok_uan:
                    raise HTTPException(status_code=422, detail=err_uan)
                emp.uan_number = uan_clean
                changed_fields.append("uan_number")

        if "esic_number" in payload or "esi_number" in payload:
            esic_raw = payload.get("esic_number") if "esic_number" in payload else payload.get("esi_number")
            if esic_raw is not None and str(esic_raw).strip():
                esic_clean = re.sub(r"[\s\-]+", "", str(esic_raw).strip())
                if not _ESIC_RE.match(esic_clean):
                    raise HTTPException(status_code=422, detail="ESIC number must be 10 or 17 numeric digits.")
                emp.esi_number = esic_clean
                emp.esic_number = esic_clean
                changed_fields.append("esic_number")

        if "applicable_pt_state" in payload or "pt_state" in payload:
            pt_val = payload.get("applicable_pt_state") or payload.get("pt_state")
            if pt_val is not None:
                pt_clean = str(pt_val).strip().upper()
                pm["applicable_pt_state"] = pt_clean
                if len(pt_clean) == 2:
                    emp.state_code = pt_clean
                changed_fields.append("applicable_pt_state")

        if "payment_mode" in payload and payload.get("payment_mode") is not None:
            pmode = str(payload["payment_mode"]).strip().upper()
            if pmode == "UPI":
                raise HTTPException(status_code=422, detail="UPI salary payouts are currently disabled.")
            if pmode not in _ALLOWED_EMP_PAYMENT_MODES:
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid payment_mode. Must be one of: {', '.join(_ALLOWED_EMP_PAYMENT_MODES)}",
                )
            pm["payment_mode"] = pmode
            changed_fields.append("payment_mode")

        if "payroll_eligible" in payload and payload.get("payroll_eligible") is not None:
            pm["payroll_eligible"] = bool(payload["payroll_eligible"])
            changed_fields.append("payroll_eligible")

        # Bank details update
        bank_keys = ("bank_account_holder_name", "bank_account_number", "bank_name", "ifsc_code", "bank_branch", "account_type")
        if any(payload.get(k) is not None for k in bank_keys):
            bank_acc = (
                await session.execute(
                    select(EmployeeBankAccount)
                    .where(EmployeeBankAccount.employee_id == employee_id)
                    .order_by(EmployeeBankAccount.is_primary.desc(), EmployeeBankAccount.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            acc_num_in = payload.get("bank_account_number")
            ifsc_in = payload.get("ifsc_code")
            bank_name_in = payload.get("bank_name")
            if bank_acc is None and (not acc_num_in or not ifsc_in or not bank_name_in):
                raise HTTPException(
                    status_code=422,
                    detail="Creating a bank account requires bank_name, bank_account_number, and ifsc_code.",
                )
            if acc_num_in is not None:
                clean_num = re.sub(r"\s+", "", str(acc_num_in)).upper()
                if len(clean_num) < 6 or len(clean_num) > 34 or not clean_num.isalnum():
                    raise HTTPException(status_code=422, detail="Bank account number must be 6-34 alphanumeric characters.")
            else:
                clean_num = bank_acc.account_number  # type: ignore[union-attr]
            if ifsc_in is not None:
                clean_ifsc = str(ifsc_in).strip().upper()
                if not _IFSC_RE.match(clean_ifsc):
                    raise HTTPException(status_code=422, detail="Invalid IFSC code format (e.g. HDFC0001234).")
            else:
                clean_ifsc = bank_acc.ifsc_code  # type: ignore[union-attr]

            if bank_acc is None:
                bank_acc = EmployeeBankAccount(
                    id=uuid.uuid4(),
                    employee_id=employee_id,
                    bank_name=str(bank_name_in).strip(),
                    account_holder_name=str(payload.get("bank_account_holder_name") or f"{emp.first_name} {emp.last_name}".strip()).strip(),
                    account_number=clean_num,
                    ifsc_code=clean_ifsc,
                    account_type=str(payload.get("account_type") or "SAVINGS").strip().upper(),
                    branch=str(payload["bank_branch"]).strip() if payload.get("bank_branch") else None,
                    is_primary=True,
                )
                session.add(bank_acc)
            else:
                if bank_name_in:
                    bank_acc.bank_name = str(bank_name_in).strip()
                if payload.get("bank_account_holder_name"):
                    bank_acc.account_holder_name = str(payload["bank_account_holder_name"]).strip()
                if acc_num_in is not None:
                    bank_acc.account_number = clean_num
                if ifsc_in is not None:
                    bank_acc.ifsc_code = clean_ifsc
                if payload.get("bank_branch") is not None:
                    bank_acc.branch = str(payload["bank_branch"]).strip() or None
                if payload.get("account_type"):
                    bank_acc.account_type = str(payload["account_type"]).strip().upper()
                bank_acc.is_primary = True
            pm["bank_verified"] = bool(payload.get("bank_verified", True))
            changed_fields.append("bank_account")

        meta["payroll_master"] = pm
        emp.role_metadata = meta
        emp.refresh_pii_blind_indexes()

        await PayrollAuditService.log_event(
            session=session,
            entity_type="EmployeePayrollMaster",
            entity_id=employee_id,
            action="UPDATE",
            company_id=company_id,
            actor_id=actor_id,
            actor_role=actor_role,
            reason=str(payload.get("reason") or "Updated employee payroll master data"),
            extra_data={
                "changed_fields": changed_fields,
                "account_number": payload.get("bank_account_number"),
                "pan_number": payload.get("pan") or payload.get("pan_number"),
                "uan_number": payload.get("uan") or payload.get("uan_number"),
            },
        )
        await session.commit()

        # Optional compensation update in master payload (uses CompensationService validation)
        if payload.get("annual_ctc_paise") is not None:
            from app.services.payroll.compensation_service import CompensationService
            eff_dt = payload.get("compensation_effective_date")
            if isinstance(eff_dt, str) and eff_dt.strip():
                eff_dt = date.fromisoformat(eff_dt.strip())
            await CompensationService.assign_or_update_compensation(
                session=session,
                employee_id=employee_id,
                company_id=company_id,
                ctc_annual_paise=int(payload["annual_ctc_paise"]),
                effective_date=eff_dt,
                remarks="Updated via employee payroll master",
                ctc_calculation_mode=str(payload.get("ctc_calculation_mode") or "LEGACY_GROSS_EQUIVALENT"),
            )

        return await cls.get_employee_master(session, employee_id=employee_id, company_id=company_id)

    @classmethod
    async def get_employee_master_history(
        cls,
        session: AsyncSession,
        *,
        employee_id: uuid.UUID,
        company_id: uuid.UUID,
    ) -> list[dict[str, Any]]:
        emp = (
            await session.execute(
                select(Employee.id).where(Employee.id == employee_id, Employee.company_id == company_id)
            )
        ).scalar_one_or_none()
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found.")
        logs = (
            await session.execute(
                select(PayrollAuditLog)
                .where(
                    PayrollAuditLog.company_id == company_id,
                    PayrollAuditLog.entity_id == employee_id,
                    PayrollAuditLog.entity_type.in_(("EmployeePayrollMaster", "EmployeeBankAccount")),
                )
                .order_by(desc(PayrollAuditLog.created_at))
                .limit(50)
            )
        ).scalars().all()
        return [
            {
                "id": str(l.id),
                "action": l.action,
                "entity_type": l.entity_type,
                "actor_id": str(l.actor_id) if l.actor_id else None,
                "actor_role": l.actor_role,
                "reason": l.reason,
                "extra_data": l.extra_data or {},
                "created_at": l.created_at.isoformat() if l.created_at else None,
            }
            for l in logs
        ]
