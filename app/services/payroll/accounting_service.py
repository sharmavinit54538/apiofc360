"""Service for Accounting exports and Journal Voucher generation."""

from __future__ import annotations

import csv
import io
import logging
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import and_, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.accounting import GLAccountMapping
from app.models.payroll import PayrollRun, Payslip
from app.models.payroll_models import (
    PaymentBatch,
    PaymentBatchItem,
    PayrollCashPayment,
    PayrollChequePayment,
    PayrollPeriod,
)
from app.services.payroll.audit_service import PayrollAuditService
from app.services.payroll.money import paise_to_rupees, rupees_to_paise

logger = logging.getLogger(__name__)


def _parse_accounting_fy(financial_year: str) -> list[tuple[int, int]]:
    try:
        start_yr = int(str(financial_year).split("-")[0].strip())
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=422,
            detail="financialYear must be formatted as YYYY-YYYY (e.g. 2026-2027).",
        ) from exc
    return [(m, start_yr) for m in range(4, 13)] + [(m, start_yr + 1) for m in range(1, 4)]


class AccountingService:
    """Generates double-entry general ledger journal entries for payroll periods or FY."""

    @classmethod
    async def export_accounting_entries(
        cls,
        session: AsyncSession,
        period_id: Optional[uuid.UUID] = None,
        financial_year: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
        export_format: str = "json",
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
    ) -> dict[str, Any]:
        period: Optional[PayrollPeriod] = None
        if period_id is not None:
            p_stmt = select(PayrollPeriod).where(PayrollPeriod.id == period_id)
            if company_id is not None:
                p_stmt = p_stmt.where(PayrollPeriod.company_id == company_id)
            period = (await session.execute(p_stmt)).scalar_one_or_none()
            if not period:
                raise HTTPException(status_code=404, detail="Payroll period not found.")
        elif not financial_year and company_id is not None:
            p_stmt = (
                select(PayrollPeriod)
                .where(PayrollPeriod.company_id == company_id, PayrollPeriod.status != "VOID")
                .order_by(desc(PayrollPeriod.period_year), desc(PayrollPeriod.period_month), desc(PayrollPeriod.created_at))
                .limit(1)
            )
            period = (await session.execute(p_stmt)).scalar_one_or_none()

        ps_stmt = select(Payslip).join(PayrollRun, PayrollRun.id == Payslip.payroll_run_id).where(
            PayrollRun.status.notin_(("CANCELLED", "VOID", "FAILED"))
        )
        if company_id:
            ps_stmt = ps_stmt.where(Payslip.company_id == company_id, PayrollRun.company_id == company_id)

        period_name = "No Active Period"
        period_month = None
        period_year = None
        run_filter_ids: Optional[list[uuid.UUID]] = None

        if period is not None:
            period_name = period.name
            period_month = period.period_month
            period_year = period.period_year
            ps_stmt = ps_stmt.where(
                Payslip.period_month == period.period_month,
                Payslip.period_year == period.period_year,
            )
            if period.legal_entity_id is not None:
                ps_stmt = ps_stmt.where(PayrollRun.legal_entity_id == period.legal_entity_id)
        elif financial_year:
            period_name = f"FY {financial_year}"
            fy_pairs = _parse_accounting_fy(financial_year)
            ps_stmt = ps_stmt.where(or_(*[and_(Payslip.period_month == m, Payslip.period_year == y) for m, y in fy_pairs]))
        else:
            ps_stmt = ps_stmt.where(Payslip.id.is_(None))

        payslips = list((await session.execute(ps_stmt)).scalars().all())
        if payslips:
            run_filter_ids = list({ps.payroll_run_id for ps in payslips})

        totals = {
            field: sum((rupees_to_paise(getattr(ps, model_field) or 0) for ps in payslips), 0)
            for field, model_field in {
                "gross": "gross_earnings", "net": "net_pay", "deductions": "total_deductions",
                "employee_pf": "employee_pf", "employer_pf": "employer_pf",
                "employee_esi": "employee_esi", "employer_esi": "employer_esi",
                "pt": "professional_tax", "tds": "tds",
            }.items()
        }
        loan_recovery_paise = 0
        lwf_emp_paise = 0
        lwf_empr_paise = 0
        reimbursement_paise = 0
        for payslip in payslips:
            gross = rupees_to_paise(payslip.gross_earnings or 0)
            deductions = rupees_to_paise(payslip.total_deductions or 0)
            net = rupees_to_paise(payslip.net_pay or 0)
            if gross - deductions != net:
                raise HTTPException(
                    status_code=409,
                    detail=f"Payslip {payslip.id} fails gross/deductions/net reconciliation.",
                )
            bd = payslip.deductions_breakup if isinstance(payslip.deductions_breakup, dict) else {}
            eb = payslip.earnings_breakup if isinstance(payslip.earnings_breakup, dict) else {}
            loan_recovery_paise += int(bd.get("advance_recovery_paise") or bd.get("loan_recovery_paise") or 0)
            lwf_emp_paise += int(bd.get("lwf_employee_paise") or bd.get("employee_lwf_paise") or 0)
            lwf_empr_paise += int(bd.get("lwf_employer_paise") or bd.get("employer_lwf_paise") or 0)
            reimbursement_paise += int(eb.get("reimbursement_paise") or 0)

        other_deductions_paise = (
            totals["deductions"]
            - totals["employee_pf"]
            - totals["employee_esi"]
            - totals["pt"]
            - totals["tds"]
            - lwf_emp_paise
            - loan_recovery_paise
        )
        if other_deductions_paise < 0:
            raise HTTPException(status_code=409, detail="Payslip statutory deductions exceed total deductions.")

        # Resolve settled Bank/Cheque vs Cash disbursements
        bank_disbursed_paise = 0
        cash_disbursed_paise = 0
        if run_filter_ids and company_id:
            bank_disbursed_paise += int(
                (
                    await session.execute(
                        select(func.coalesce(func.sum(PaymentBatchItem.amount_paise), 0))
                        .join(PaymentBatch, PaymentBatchItem.batch_id == PaymentBatch.id)
                        .where(
                            PaymentBatch.company_id == company_id,
                            PaymentBatch.run_id.in_(run_filter_ids),
                            PaymentBatch.payment_mode != "CASH",
                            PaymentBatchItem.status.in_(("PAID", "SUCCESS")),
                        )
                    )
                ).scalar()
                or 0
            )
            bank_disbursed_paise += int(
                (
                    await session.execute(
                        select(func.coalesce(func.sum(PayrollChequePayment.amount_paise), 0)).where(
                            PayrollChequePayment.company_id == company_id,
                            PayrollChequePayment.payroll_run_id.in_(run_filter_ids),
                            PayrollChequePayment.status == "CLEARED",
                        )
                    )
                ).scalar()
                or 0
            )
            cash_disbursed_paise += int(
                (
                    await session.execute(
                        select(func.coalesce(func.sum(PayrollCashPayment.amount_paise), 0)).where(
                            PayrollCashPayment.company_id == company_id,
                            PayrollCashPayment.payroll_run_id.in_(run_filter_ids),
                            PayrollCashPayment.status.in_(("PAID", "ACKNOWLEDGED", "RECONCILED")),
                        )
                    )
                ).scalar()
                or 0
            )
        total_settled_paise = min(totals["net"], bank_disbursed_paise + cash_disbursed_paise)
        bank_clear_p = min(bank_disbursed_paise, total_settled_paise)
        cash_clear_p = max(0, total_settled_paise - bank_clear_p)
        unpaid_net_p = max(0, totals["net"] - bank_clear_p - cash_clear_p)

        salary_expense_only_p = max(0, totals["gross"] - reimbursement_paise)
        entries_paise = [
            # Accrual Debits
            {"account_code": "5001", "account_name": "Salary Expense", "debit_paise": salary_expense_only_p, "credit_paise": 0, "narration": f"Salary expense {period_name}"},
            {"account_code": "5004", "account_name": "Reimbursement Expense", "debit_paise": reimbursement_paise, "credit_paise": 0, "narration": f"Reimbursements {period_name}"},
            {"account_code": "5002", "account_name": "Employer Contribution Expense (PF/LWF)", "debit_paise": totals["employer_pf"] + lwf_empr_paise, "credit_paise": 0, "narration": f"Employer PF/LWF {period_name}"},
            {"account_code": "5003", "account_name": "Employer ESI Expense", "debit_paise": totals["employer_esi"], "credit_paise": 0, "narration": f"Employer ESI {period_name}"},
            # Accrual Credits & Settlement Clearing
            {"account_code": "2001", "account_name": "Salary Payable", "debit_paise": 0, "credit_paise": unpaid_net_p, "narration": f"Unpaid net salary payable {period_name}"},
            {"account_code": "1001", "account_name": "Bank Account", "debit_paise": 0, "credit_paise": bank_clear_p, "narration": f"Bank/Cheque salary disbursement {period_name}"},
            {"account_code": "1002", "account_name": "Cash Account", "debit_paise": 0, "credit_paise": cash_clear_p, "narration": f"Cash salary disbursement {period_name}"},
            {"account_code": "2002", "account_name": "PF Payable", "debit_paise": 0, "credit_paise": totals["employee_pf"] + totals["employer_pf"], "narration": f"PF payable {period_name}"},
            {"account_code": "2003", "account_name": "ESI Payable", "debit_paise": 0, "credit_paise": totals["employee_esi"] + totals["employer_esi"], "narration": f"ESI payable {period_name}"},
            {"account_code": "2004", "account_name": "Professional Tax Payable", "debit_paise": 0, "credit_paise": totals["pt"], "narration": f"PT payable {period_name}"},
            {"account_code": "2005", "account_name": "TDS Payable", "debit_paise": 0, "credit_paise": totals["tds"], "narration": f"TDS payable {period_name}"},
            {"account_code": "2007", "account_name": "LWF Payable", "debit_paise": 0, "credit_paise": lwf_emp_paise + lwf_empr_paise, "narration": f"LWF payable {period_name}"},
            {"account_code": "2008", "account_name": "Loan Recovery", "debit_paise": 0, "credit_paise": loan_recovery_paise, "narration": f"Loan recovery {period_name}"},
            {"account_code": "2006", "account_name": "Other Deductions Payable", "debit_paise": 0, "credit_paise": other_deductions_paise, "narration": f"Other deductions {period_name}"},
        ]

        # Apply tenant GL mapping overrides if configured
        if company_id is not None:
            gl_rows = (
                await session.execute(
                    select(GLAccountMapping).where(GLAccountMapping.company_id == company_id, GLAccountMapping.is_active == True)  # noqa: E712
                )
            ).scalars().all()
            if gl_rows:
                by_name = {m.source_key: m for m in gl_rows}
                for e in entries_paise:
                    if e["account_code"] == "5001" and "SALARIES_EXPENSE" in by_name:
                        e["account_code"] = by_name["SALARIES_EXPENSE"].account_code
                        e["account_name"] = by_name["SALARIES_EXPENSE"].account_name

        # Filter zero lines unless full ledger empty
        active_entries_paise = [e for e in entries_paise if e["debit_paise"] > 0 or e["credit_paise"] > 0]
        total_debits_paise = sum(e["debit_paise"] for e in active_entries_paise)
        total_credits_paise = sum(e["credit_paise"] for e in active_entries_paise)
        if total_debits_paise != total_credits_paise:
            raise HTTPException(status_code=409, detail="Payroll journal does not balance exactly to the paise.")

        journal_entries = [
            {
                **entry,
                "debit": float(paise_to_rupees(entry["debit_paise"])),
                "credit": float(paise_to_rupees(entry["credit_paise"])),
            }
            for entry in active_entries_paise
        ]

        await PayrollAuditService.log_event(
            session=session,
            entity_type="AccountingExport",
            entity_id=period.id if period else None,
            action="EXPORT",
            company_id=company_id,
            actor_id=actor_id,
            actor_role=actor_role,
            reason=f"Accounting export ({export_format}) for {period_name}",
            extra_data={"financial_year": financial_year, "total_debits_paise": total_debits_paise},
        )
        await session.commit()

        result: dict[str, Any] = {
            "journal_reference": f"JV-{period_name.replace(' ', '-')}-{len(payslips)}",
            "period_id": str(period.id) if period else None,
            "financial_year": financial_year,
            "period_name": period_name,
            "period_month": period_month,
            "period_year": period_year,
            "currency": "INR",
            "posting_status": "POSTED" if payslips else "EMPTY",
            "is_balanced": total_debits_paise == total_credits_paise,
            "total_debits": float(paise_to_rupees(total_debits_paise)),
            "total_credits": float(paise_to_rupees(total_credits_paise)),
            "total_debits_paise": total_debits_paise,
            "total_credits_paise": total_credits_paise,
            "entries": journal_entries,
        }

        fmt_lower = str(export_format or "json").lower().strip()
        if fmt_lower in {"csv", "tally_csv"}:
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["Journal Ref", "Period", "Account Code", "Account Name", "Debit", "Credit", "Narration", "Currency"])
            for e in journal_entries:
                w.writerow([result["journal_reference"], period_name, e["account_code"], e["account_name"], f"{e['debit']:.2f}", f"{e['credit']:.2f}", e["narration"], "INR"])
            result["file_content"] = buf.getvalue().encode("utf-8-sig")
            result["media_type"] = "text/csv; charset=utf-8"
            result["filename"] = f"accounting_{period_name.replace(' ', '_')}.csv"
        elif fmt_lower == "xlsx":
            import openpyxl
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Accounting Journal"
            ws.append(["Journal Ref", "Period", "Account Code", "Account Name", "Debit", "Credit", "Narration", "Currency"])
            for e in journal_entries:
                ws.append([result["journal_reference"], period_name, e["account_code"], e["account_name"], e["debit"], e["credit"], e["narration"], "INR"])
            bio = io.BytesIO()
            wb.save(bio)
            result["file_content"] = bio.getvalue()
            result["media_type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            result["filename"] = f"accounting_{period_name.replace(' ', '_')}.xlsx"
        elif fmt_lower == "tally_xml":
            env = ET.Element("ENVELOPE")
            hdr = ET.SubElement(env, "HEADER")
            ET.SubElement(hdr, "TALLYREQUEST").text = "Import Data"
            body = ET.SubElement(env, "BODY")
            imp = ET.SubElement(ET.SubElement(body, "IMPORTDATA"), "REQUESTDATA")
            msg = ET.SubElement(imp, "TALLYMESSAGE")
            vch = ET.SubElement(msg, "VOUCHER", {"VCHTYPE": "Journal", "ACTION": "Create"})
            vch_date = (period.pay_date.strftime("%Y%m%d") if period and period.pay_date else datetime.now(timezone.utc).strftime("%Y%m%d"))
            ET.SubElement(vch, "DATE").text = vch_date
            ET.SubElement(vch, "VOUCHERTYPENAME").text = "Journal"
            ET.SubElement(vch, "VOUCHERNUMBER").text = result["journal_reference"]
            ET.SubElement(vch, "NARRATION").text = f"Payroll Journal {period_name}"
            for e in active_entries_paise:
                line = ET.SubElement(vch, "ALLLEDGERENTRIES.LIST")
                ET.SubElement(line, "LEDGERNAME").text = e["account_name"]
                ET.SubElement(line, "ISDEEMEDPOSITIVE").text = "Yes" if e["debit_paise"] else "No"
                signed_amt = e["debit_paise"] if e["debit_paise"] else -e["credit_paise"]
                ET.SubElement(line, "AMOUNT").text = f"{signed_amt / 100:.2f}"
            result["file_content"] = ET.tostring(env, encoding="unicode").encode("utf-8")
            result["media_type"] = "application/xml; charset=utf-8"
            result["filename"] = f"tally_{period_name.replace(' ', '_')}.xml"

        return result


class EnterpriseAccountingService:
    """Tenant-scoped, exact-paise ERP journals and reconciliation."""

    DEFAULT_ACCOUNTS = {
        "SALARIES_EXPENSE": ("5001", "Salaries & Wages Expense", "EXPENSE"),
        "EMPLOYER_PF_EXPENSE": ("5002", "Employer PF Contribution", "EXPENSE"),
        "EMPLOYER_ESI_EXPENSE": ("5003", "Employer ESI Contribution", "EXPENSE"),
        "NET_SALARIES_PAYABLE": ("2001", "Net Salaries Payable", "LIABILITY"),
        "PF_PAYABLE": ("2002", "PF Payable", "LIABILITY"),
        "ESI_PAYABLE": ("2003", "ESI Payable", "LIABILITY"),
        "PT_PAYABLE": ("2004", "Professional Tax Payable", "LIABILITY"),
        "TDS_PAYABLE": ("2005", "TDS on Salaries Payable", "LIABILITY"),
        "OTHER_DEDUCTIONS_PAYABLE": ("2006", "Other Payroll Deductions Payable", "LIABILITY"),
        "EMPLOYEE_EXPENSE": ("5100", "Employee Expense", "EXPENSE"),
        "EXPENSE_PAYABLE": ("2100", "Expense Reimbursement Payable", "LIABILITY"),
    }

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @staticmethod
    def _paise(value) -> int:
        from decimal import Decimal, ROUND_HALF_UP
        return int((Decimal(str(value or 0)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    async def upsert_mapping(
        self, *, company_id: uuid.UUID, provider: str, source_key: str,
        account_code: str, account_name: str, account_type: str,
    ):
        from app.models.accounting import GLAccountMapping
        provider, source_key = provider.upper(), source_key.upper()
        if provider not in {"TALLY", "ZOHO", "GENERIC"} or source_key not in self.DEFAULT_ACCOUNTS:
            raise ValueError("Unsupported accounting provider or source account key.")
        mapping = (await self.session.execute(select(GLAccountMapping).where(
            GLAccountMapping.company_id == company_id, GLAccountMapping.provider == provider,
            GLAccountMapping.source_key == source_key,
        ))).scalar_one_or_none()
        mapping = mapping or GLAccountMapping(id=uuid.uuid4(), company_id=company_id, provider=provider, source_key=source_key)
        mapping.account_code = account_code.strip()
        mapping.account_name = account_name.strip()
        mapping.account_type = account_type.upper()
        mapping.is_active = True
        self.session.add(mapping)
        await self.session.commit()
        return mapping

    async def _mappings(self, company_id: uuid.UUID, provider: str) -> dict:
        from app.models.accounting import GLAccountMapping
        rows = (await self.session.execute(select(GLAccountMapping).where(
            GLAccountMapping.company_id == company_id, GLAccountMapping.provider == provider,
            GLAccountMapping.is_active.is_(True),
        ))).scalars().all()
        return {row.source_key: row for row in rows}

    async def build_journal(self, *, company_id: uuid.UUID, period_id: uuid.UUID, provider: str = "GENERIC") -> dict[str, Any]:
        from app.models.accounting import GLAccountMapping
        from app.models.payroll import PayrollRun
        provider = provider.upper()
        period = (await self.session.execute(select(PayrollPeriod).where(
            PayrollPeriod.id == period_id, PayrollPeriod.company_id == company_id,
        ))).scalar_one_or_none()
        if period is None:
            raise LookupError("Payroll period not found in this tenant.")
        stmt = select(Payslip).join(PayrollRun, PayrollRun.id == Payslip.payroll_run_id).where(
            Payslip.company_id == company_id, Payslip.period_month == period.period_month,
            Payslip.period_year == period.period_year, PayrollRun.company_id == company_id,
        )
        if period.legal_entity_id is not None:
            stmt = stmt.where(PayrollRun.legal_entity_id == period.legal_entity_id)
        payslips = (await self.session.execute(stmt)).scalars().all()
        totals = {key: sum((self._paise(getattr(payslip, field)) for payslip in payslips), 0) for key, field in {
            "gross": "gross_earnings", "net": "net_pay", "employee_pf": "employee_pf",
            "employer_pf": "employer_pf", "employee_esi": "employee_esi", "employer_esi": "employer_esi",
            "pt": "professional_tax", "tds": "tds", "deductions": "total_deductions",
        }.items()}
        other_deductions = totals["deductions"] - totals["employee_pf"] - totals["employee_esi"] - totals["pt"] - totals["tds"]
        if other_deductions < 0:
            raise ValueError("Payslip deduction breakup exceeds total deductions.")
        raw_entries = [
            ("SALARIES_EXPENSE", totals["gross"], 0),
            ("EMPLOYER_PF_EXPENSE", totals["employer_pf"], 0),
            ("EMPLOYER_ESI_EXPENSE", totals["employer_esi"], 0),
            ("NET_SALARIES_PAYABLE", 0, totals["net"]),
            ("PF_PAYABLE", 0, totals["employee_pf"] + totals["employer_pf"]),
            ("ESI_PAYABLE", 0, totals["employee_esi"] + totals["employer_esi"]),
            ("PT_PAYABLE", 0, totals["pt"]), ("TDS_PAYABLE", 0, totals["tds"]),
            ("OTHER_DEDUCTIONS_PAYABLE", 0, other_deductions),
        ]
        mappings = await self._mappings(company_id, provider)
        entries = []
        for source_key, debit, credit in raw_entries:
            if debit == 0 and credit == 0:
                continue
            mapping = mappings.get(source_key)
            code, name, account_type = (
                (mapping.account_code, mapping.account_name, mapping.account_type)
                if mapping else self.DEFAULT_ACCOUNTS[source_key]
            )
            entries.append({
                "source_key": source_key, "account_code": code, "account_name": name,
                "account_type": account_type, "debit_paise": debit, "credit_paise": credit,
            })
        debit_total = sum(entry["debit_paise"] for entry in entries)
        credit_total = sum(entry["credit_paise"] for entry in entries)
        if debit_total != credit_total:
            raise ValueError("Payroll journal is not balanced; verify payslip net pay and deductions.")
        return {
            "period_id": str(period.id), "period_name": period.name, "provider": provider,
            "currency": "INR", "payslip_count": len(payslips), "entries": entries,
            "total_debit_paise": debit_total, "total_credit_paise": credit_total, "is_balanced": True,
        }

    async def export_journal(self, *, company_id: uuid.UUID, period_id: uuid.UUID, export_format: str) -> dict[str, Any]:
        import csv
        import io
        import xml.etree.ElementTree as ET
        export_format = export_format.upper()
        provider = "TALLY" if export_format.startswith("TALLY") else "ZOHO" if export_format.startswith("ZOHO") else "GENERIC"
        journal = await self.build_journal(company_id=company_id, period_id=period_id, provider=provider)
        if export_format == "TALLY_XML":
            envelope = ET.Element("ENVELOPE")
            header = ET.SubElement(envelope, "HEADER")
            ET.SubElement(header, "TALLYREQUEST").text = "Import Data"
            body = ET.SubElement(envelope, "BODY")
            data = ET.SubElement(ET.SubElement(body, "IMPORTDATA"), "REQUESTDATA")
            message = ET.SubElement(data, "TALLYMESSAGE")
            voucher = ET.SubElement(message, "VOUCHER", {"VCHTYPE": "Journal", "ACTION": "Create"})
            ET.SubElement(voucher, "DATE").text = journal["period_id"] and (await self.session.get(PayrollPeriod, period_id)).pay_date.strftime("%Y%m%d")
            ET.SubElement(voucher, "VOUCHERTYPENAME").text = "Journal"
            ET.SubElement(voucher, "NARRATION").text = f"Payroll {journal['period_name']}"
            for entry in journal["entries"]:
                line = ET.SubElement(voucher, "ALLLEDGERENTRIES.LIST")
                ET.SubElement(line, "LEDGERNAME").text = entry["account_name"]
                ET.SubElement(line, "ISDEEMEDPOSITIVE").text = "Yes" if entry["debit_paise"] else "No"
                amount = entry["debit_paise"] if entry["debit_paise"] else -entry["credit_paise"]
                ET.SubElement(line, "AMOUNT").text = f"{amount / 100:.2f}"
            content = ET.tostring(envelope, encoding="unicode")
            media_type, extension = "application/xml", "xml"
        elif export_format in {"TALLY_CSV", "ZOHO_CSV"}:
            output = io.StringIO()
            writer = csv.writer(output, lineterminator="\n")
            writer.writerow(["Period", "Account Code", "Account Name", "Debit", "Credit", "Currency"])
            for entry in journal["entries"]:
                writer.writerow([journal["period_name"], entry["account_code"], entry["account_name"],
                                 f"{entry['debit_paise'] / 100:.2f}", f"{entry['credit_paise'] / 100:.2f}", "INR"])
            content, media_type, extension = output.getvalue(), "text/csv", "csv"
        elif export_format == "ZOHO_JSON":
            import json
            content = json.dumps({
                "journal_entries": [{
                    "journal_date": (await self.session.get(PayrollPeriod, period_id)).pay_date.isoformat(),
                    "reference_number": f"PAYROLL-{period_id}", "notes": f"Payroll {journal['period_name']}",
                    "line_items": [{
                        "account_code": entry["account_code"], "description": entry["account_name"],
                        "debit": f"{entry['debit_paise'] / 100:.2f}", "credit": f"{entry['credit_paise'] / 100:.2f}",
                    } for entry in journal["entries"]],
                }], "currency_code": "INR",
            }, separators=(",", ":"))
            media_type, extension = "application/json", "json"
        else:
            raise ValueError("Export format must be TALLY_XML, TALLY_CSV, ZOHO_JSON, or ZOHO_CSV.")
        return {"content": content, "media_type": media_type, "file_name": f"payroll-{period_id}.{extension}", "journal": journal}

    async def post_expense(
        self, *, company_id: uuid.UUID, expense_date, category: str, amount_paise: int,
        description: str, idempotency_key: str, employee_id: uuid.UUID | None = None,
        external_reference: str | None = None,
    ):
        from app.models.accounting import ExpensePosting
        from app.models.employee import Employee
        existing = (await self.session.execute(select(ExpensePosting).where(
            ExpensePosting.company_id == company_id, ExpensePosting.idempotency_key == idempotency_key,
        ))).scalar_one_or_none()
        if existing:
            if (
                existing.amount_paise != int(amount_paise)
                or existing.category != category.strip().upper()
                or existing.employee_id != employee_id
            ):
                raise ValueError("Expense idempotency key was reused for a different payload.")
            return existing
        if amount_paise <= 0 or not description.strip() or not idempotency_key.strip():
            raise ValueError("Expense amount, description, and idempotency key are required.")
        if employee_id:
            employee = (await self.session.execute(select(Employee).where(
                Employee.id == employee_id, Employee.company_id == company_id, Employee.is_deleted.is_(False),
            ))).scalar_one_or_none()
            if employee is None:
                raise LookupError("Expense employee not found in this tenant.")
        expense = ExpensePosting(
            id=uuid.uuid4(), company_id=company_id, employee_id=employee_id, expense_date=expense_date,
            category=category.strip().upper(), amount_paise=int(amount_paise), description=description.strip(),
            idempotency_key=idempotency_key.strip(), external_reference=external_reference,
        )
        self.session.add(expense)
        await self.session.commit()
        return expense

    async def reconcile_gl(
        self, *, company_id: uuid.UUID, period_id: uuid.UUID,
        provider: str, external_entries: list[dict],
    ):
        from app.models.accounting import GLReconciliationReport
        journal = await self.build_journal(company_id=company_id, period_id=period_id, provider=provider)
        external_total = sum(int(entry.get("debit_paise", 0)) for entry in external_entries)
        external_credits = sum(int(entry.get("credit_paise", 0)) for entry in external_entries)
        internal_by_account = {
            entry["account_code"]: entry["debit_paise"] - entry["credit_paise"] for entry in journal["entries"]
        }
        external_by_account: dict[str, int] = {}
        for entry in external_entries:
            code = str(entry.get("account_code") or "")
            external_by_account[code] = external_by_account.get(code, 0) + int(entry.get("debit_paise", 0)) - int(entry.get("credit_paise", 0))
        account_differences = [{
            "account_code": code, "internal_net_paise": internal_by_account.get(code, 0),
            "external_net_paise": external_by_account.get(code, 0),
            "difference_paise": internal_by_account.get(code, 0) - external_by_account.get(code, 0),
        } for code in sorted(set(internal_by_account) | set(external_by_account))
        if internal_by_account.get(code, 0) != external_by_account.get(code, 0)]
        difference = journal["total_debit_paise"] - external_total
        balanced_external = external_total == external_credits
        status_value = "MATCHED" if difference == 0 and not account_differences and balanced_external else "MISMATCH"
        report = GLReconciliationReport(
            id=uuid.uuid4(), company_id=company_id, period_id=period_id, provider=provider.upper(),
            internal_total_paise=journal["total_debit_paise"], external_total_paise=external_total,
            difference_paise=difference, status=status_value,
            report_json={"account_differences": account_differences, "external_is_balanced": balanced_external},
        )
        self.session.add(report)
        await self.session.commit()
        return report
