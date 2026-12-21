"""Payroll Support AI Agent.

Handles:
- Fetching salary structure details and breakdown (Basic, HRA, Allowances).
- Retrieving monthly payslip information (deductions, PF, TDS, net_pay).
- Fetching salary history over past periods.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll import PayrollRun, Payslip
from app.repositories.ai_payroll_repository import VOID
from app.services.payroll.payslip_service import FINALIZED_RUN_STATUSES

logger = logging.getLogger(__name__)


class PayrollAgent:
    """Specialized agent handling payslip queries, deductions, and salary logs."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    @staticmethod
    def _slips(company_id: uuid.UUID, employee_id: uuid.UUID):
        if not company_id:
            raise ValueError("Tenant scope required")
        return (select(Payslip).join(PayrollRun, Payslip.payroll_run_id == PayrollRun.id)
                .where(Payslip.company_id == company_id, PayrollRun.company_id == company_id,
                       Payslip.employee_id == employee_id, PayrollRun.status.in_(FINALIZED_RUN_STATUSES),
                       Payslip.status.not_in(VOID), Payslip.payment_status.not_in(VOID))
                .order_by(Payslip.period_year.desc(), Payslip.period_month.desc()))

    async def get_latest_payslip(self, company_id: uuid.UUID, employee_id: uuid.UUID) -> dict[str, Any]:
        payslip = await self.db.scalar(self._slips(company_id, employee_id).limit(1))
        if payslip is not None:
            return {
                "payslip_id": str(payslip.id),
                "number": payslip.payslip_number,
                "period": f"{payslip.period_year}-{payslip.period_month:02d}",
                "earnings": {
                    "basic": float(payslip.basic),
                    "hra": float(payslip.hra),
                    "conveyance": float(payslip.conveyance),
                    "special_allowance": float(payslip.special_allowance),
                    "bonus": float(payslip.bonus),
                    "gross": float(payslip.gross_earnings),
                },
                "deductions": {
                    "provident_fund": float(payslip.employee_pf),
                    "esi": float(payslip.employee_esi),
                    "professional_tax": float(payslip.professional_tax),
                    "tax_deducted_at_source_tds": float(payslip.tds),
                    "total_deductions": float(payslip.total_deductions),
                },
                "net_pay": float(payslip.net_pay),
                "status": payslip.payment_status,
                "pdf_available": payslip.pdf_path is not None,
            }

        return {}

    async def get_salary_history(self, company_id: uuid.UUID, employee_id: uuid.UUID) -> list[dict[str, Any]]:
        payslips = await self.db.scalars(self._slips(company_id, employee_id).limit(6))
        history = []
        for p in payslips:
            history.append({
                "period": f"{p.period_year}-{p.period_month:02d}",
                "number": p.payslip_number,
                "gross": float(p.gross_earnings),
                "deductions": float(p.total_deductions),
                "net_pay": float(p.net_pay),
                "status": p.payment_status,
            })

        return history
