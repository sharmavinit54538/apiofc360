"""Service for Dynamic Payroll Reports and Exports using Strategy Pattern."""

from __future__ import annotations

import csv
import io
import logging
import uuid
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException, status
from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.payroll import Payslip
from app.models.payroll_models import PayrollPeriod, PayrollReportExport

logger = logging.getLogger(__name__)


class PayrollReportService:
    """Dynamic query builder and registry for payroll reports."""

    _REGISTRY: Dict[str, Callable] = {}

    @classmethod
    def register_builder(cls, report_key: str):
        def decorator(fn: Callable):
            cls._REGISTRY[report_key.lower()] = fn
            return fn
        return decorator

    @classmethod
    async def get_report_data(
        cls,
        session: AsyncSession,
        report_key: str,
        filters: dict[str, Any],
        page: int = 1,
        limit: int = 50,
        sort_by: Optional[str] = None,
        sort_dir: Optional[str] = "asc",
        company_id: Optional[uuid.UUID] = None,
    ) -> dict[str, Any]:
        if company_id is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Company tenant scope is required.")

        key = report_key.lower().replace("-", "_")

        # Project only the exact scalar columns needed (avoids snapshot JSON blobs and encrypted PII columns)
        stmt = (
            select(
                Payslip.id.label("payslip_id"),
                Payslip.period_month,
                Payslip.period_year,
                Payslip.gross_earnings,
                Payslip.total_deductions,
                Payslip.net_pay,
                Payslip.payment_status,
                Payslip.basic,
                Payslip.hra,
                Payslip.special_allowance,
                Payslip.other_allowances_total,
                Payslip.employee_pf,
                Payslip.employee_esi,
                Payslip.professional_tax,
                Payslip.tds,
                Employee.employee_id.label("employee_code"),
                Employee.first_name,
                Employee.last_name,
                Employee.department,
                Employee.designation,
                Employee.employment_type,
                func.count(Payslip.id).over().label("_total_count"),
            )
            .join(Employee, Payslip.employee_id == Employee.id)
            .where(Payslip.company_id == company_id)
        )

        period_id = filters.get("periodId") or filters.get("period_id")
        if period_id:
            try:
                p_uuid = uuid.UUID(str(period_id))
                p_stmt = select(PayrollPeriod).where(
                    PayrollPeriod.id == p_uuid,
                    PayrollPeriod.company_id == company_id,
                )
                p_obj = (await session.execute(p_stmt)).scalar_one_or_none()
                if p_obj:
                    stmt = stmt.where(
                        Payslip.period_month == p_obj.period_month,
                        Payslip.period_year == p_obj.period_year,
                    )
                else:
                    stmt = stmt.where(Payslip.id.is_(None))
            except ValueError:
                pass

        month = filters.get("month")
        if month:
            stmt = stmt.where(Payslip.period_month == int(month))

        emp_id = filters.get("employeeId")
        if emp_id:
            try:
                stmt = stmt.where(Payslip.employee_id == uuid.UUID(str(emp_id)))
            except ValueError:
                pass

        department = filters.get("department")
        if department:
            stmt = stmt.where(Employee.department == department)

        designation = filters.get("designation")
        if designation:
            stmt = stmt.where(Employee.designation == designation)

        payment_status = filters.get("paymentStatus")
        if payment_status:
            stmt = stmt.where(Payslip.payment_status == payment_status.upper())

        offset = max(0, (page - 1) * limit)
        data_stmt = stmt.order_by(desc(Payslip.created_at)).offset(offset).limit(limit)

        records = (await session.execute(data_stmt)).all()
        if records:
            total = int(records[0]._total_count or 0)
        elif offset > 0:
            count_stmt = select(func.count()).select_from(stmt.with_only_columns(Payslip.id).subquery())
            total = (await session.execute(count_stmt)).scalar() or 0
        else:
            total = 0

        rows = []
        for r in records:
            name = f"{r.first_name} {r.last_name}".strip()
            row = {
                "payslip_id": str(r.payslip_id),
                "employee_id": r.employee_code,
                "name": name,
                "department": r.department,
                "designation": r.designation,
                "employment_type": r.employment_type,
                "allowances": float(r.special_allowance + r.other_allowances_total),
                "period": f"{r.period_month:02d}/{r.period_year}",
                "gross_earnings": float(r.gross_earnings),
                "total_deductions": float(r.total_deductions),
                "net_pay": float(r.net_pay),
                "payment_status": r.payment_status,
                "basic": float(r.basic),
                "hra": float(r.hra),
                "pf": float(r.employee_pf),
                "esi": float(r.employee_esi),
                "pt": float(r.professional_tax),
                "tds": float(r.tds),
            }
            rows.append(row)

        return {
            "report_key": report_key,
            "total_records": total,
            "data": rows,
        }

    @classmethod
    async def generate_export(
        cls,
        session: AsyncSession,
        export_id: uuid.UUID,
        report_key: str,
        file_format: str,
        filters: dict[str, Any],
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollReportExport:
        if company_id is None and isinstance(filters, dict) and filters.get("company_id"):
            try:
                company_id = uuid.UUID(str(filters["company_id"]))
            except ValueError:
                company_id = None
        if company_id is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Company tenant scope is required.")
        stmt = select(PayrollReportExport).where(
            PayrollReportExport.id == export_id,
            PayrollReportExport.company_id == company_id,
        )
        export_rec = (await session.execute(stmt)).scalar_one_or_none()
        if not export_rec:
            export_rec = PayrollReportExport(
                id=export_id,
                company_id=company_id,
                report_key=report_key,
                file_format=file_format,
                file_name=f"{report_key}_{export_id.hex[:6]}.{file_format}",
                status="PROCESSING",
                filters=filters,
            )
            session.add(export_rec)
            await session.commit()

        # Fetch data
        data_res = await cls.get_report_data(
            session, report_key, filters, page=1, limit=10000, company_id=company_id
        )
        rows = data_res["data"]

        output = io.StringIO()
        if rows:
            headers = list(rows[0].keys())
            writer = csv.DictWriter(output, fieldnames=headers)
            writer.writeheader()
            for r in rows:
                writer.writerow(r)
        else:
            output.write("No data available for the given filters.\n")

        export_rec.file_content = output.getvalue()
        export_rec.status = "COMPLETED"
        await session.commit()
        await session.refresh(export_rec)
        return export_rec

    @classmethod
    async def get_export_download(
        cls,
        session: AsyncSession,
        export_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
    ) -> tuple[bytes, str]:
        if company_id is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Company tenant scope is required.")
        stmt = select(PayrollReportExport).where(
            PayrollReportExport.id == export_id,
            PayrollReportExport.company_id == company_id,
        )
        export_rec = (await session.execute(stmt)).scalar_one_or_none()
        if not export_rec:
            raise HTTPException(status_code=404, detail="Export not found.")

        content = export_rec.file_content or "No content"
        return content.encode("utf-8"), export_rec.file_name
