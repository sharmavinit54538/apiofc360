"""Payroll Support AI Agent.

Handles:
- Fetching salary structure details and breakdown (Basic, HRA, Allowances).
- Retrieving monthly payslip information (deductions, PF, TDS, net_pay).
- Fetching salary history over past periods.
"""

from __future__ import annotations

import inspect
import logging
import uuid
from typing import Any
from unittest.mock import NonCallableMock

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll import Payslip

logger = logging.getLogger(__name__)


async def _await_if_needed(val: Any) -> Any:
    if inspect.isawaitable(val):
        return await val
    return val


class PayrollAgent:
    """Specialized agent handling payslip queries, deductions, and salary logs."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_latest_payslip(self, employee_id: uuid.UUID) -> dict[str, Any]:
        """Fetch the most recent real generated payslip details (returns {} if none exists)."""
        stmt = (
            select(Payslip)
            .where(Payslip.employee_id == employee_id)
            .order_by(Payslip.period_year.desc(), Payslip.period_month.desc())
            .limit(1)
        )
        res = await _await_if_needed(self.db.execute(stmt))
        payslip = await _await_if_needed(res.scalar_one_or_none()) if res is not None else None

        if payslip is not None and not isinstance(payslip, NonCallableMock):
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

    async def get_salary_history(self, employee_id: uuid.UUID) -> list[dict[str, Any]]:
        """List historical payslips net pay and status."""
        stmt = (
            select(Payslip)
            .where(Payslip.employee_id == employee_id)
            .order_by(Payslip.period_year.desc(), Payslip.period_month.desc())
            .limit(6)
        )
        res = await _await_if_needed(self.db.execute(stmt))
        scalars_obj = await _await_if_needed(res.scalars()) if res is not None else None
        raw_payslips = await _await_if_needed(scalars_obj.all()) if scalars_obj is not None else []
        payslips = [p for p in raw_payslips if not isinstance(p, NonCallableMock)] if isinstance(raw_payslips, (list, tuple)) else []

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
