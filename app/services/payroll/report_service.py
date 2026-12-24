"""Service for all 9 Payroll Report Categories with safe CSV, Excel (XLSX), and PDF exports."""

from __future__ import annotations

import csv
import io
import logging
import uuid
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, status
from sqlalchemy import and_, desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.employee_bank_account import EmployeeBankAccount
from app.models.payroll import PayrollRun, Payslip
from app.models.payroll_models import PaymentBatchItem, PayrollPeriod, PayrollReportExport
from app.services.payroll.accounting_service import AccountingService
from app.services.payroll.money import as_decimal

logger = logging.getLogger(__name__)


def _safe_csv_cell(val: Any) -> str:
    """Neutralize CSV/Excel formula injection (=, +, -, @, tab, CR)."""
    if val is None:
        return ""
    s = str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _mask_acc(acc: Optional[str]) -> str:
    if not acc:
        return "—"
    clean = str(acc).strip()
    if len(clean) <= 4:
        return clean
    return ("*" * min(8, len(clean) - 4)) + clean[-4:]


def _parse_fy_pairs(financial_year: Optional[str]) -> Optional[list[tuple[int, int]]]:
    if not financial_year or "-" not in str(financial_year):
        return None
    try:
        start_yr = int(str(financial_year).split("-")[0].strip())
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="financialYear must be formatted as YYYY-YYYY (e.g. 2026-2027).") from exc
    return [(m, start_yr) for m in range(4, 13)] + [(m, start_yr + 1) for m in range(1, 4)]


class PayrollReportService:
    """Dynamic query builder and exporter for all 9 Indian payroll report categories."""

    _REGISTRY: Dict[str, Callable] = {}

    REPORT_ALIASES = {
        "payroll_register": "payroll_register",
        "register": "payroll_register",
        "salary_statement": "salary_statement",
        "department_payroll": "department_payroll",
        "department_wise_payroll": "department_payroll",
        "department_wise": "department_payroll",
        "cost_center_payroll": "cost_center_payroll",
        "cost_center_wise_payroll": "cost_center_payroll",
        "cost_center": "cost_center_payroll",
        "bank_advice": "bank_advice",
        "bank_advice_report": "bank_advice",
        "payroll_variance": "payroll_variance",
        "variance": "payroll_variance",
        "variance_report": "payroll_variance",
        "headcount": "headcount",
        "headcount_report": "headcount",
        "ytd_summary": "ytd_summary",
        "ytd_payroll_summary": "ytd_summary",
        "ytd": "ytd_summary",
        "accounting_journal": "accounting_journal",
        "accounting_journal_export": "accounting_journal",
        "accounting": "accounting_journal",
    }

    @classmethod
    def register_builder(cls, report_key: str):
        def decorator(fn: Callable):
            cls._REGISTRY[report_key.lower()] = fn
            return fn
        return decorator

    @classmethod
    async def _load_filtered_payslips(
        cls, session: AsyncSession, company_id: uuid.UUID, filters: dict[str, Any]
    ) -> tuple[list[tuple[Payslip, Employee]], Optional[PayrollPeriod]]:
        stmt = (
            select(Payslip, Employee)
            .join(Employee, Payslip.employee_id == Employee.id)
            .join(PayrollRun, PayrollRun.id == Payslip.payroll_run_id)
            .where(
                Payslip.company_id == company_id,
                Employee.company_id == company_id,
                PayrollRun.status.notin_(("CANCELLED", "VOID", "FAILED")),
            )
        )
        period_obj: Optional[PayrollPeriod] = None
        period_id = filters.get("periodId") or filters.get("period_id")
        if period_id:
            p_uuid = uuid.UUID(str(period_id)) if not isinstance(period_id, uuid.UUID) else period_id
            period_obj = (
                await session.execute(
                    select(PayrollPeriod).where(PayrollPeriod.id == p_uuid, PayrollPeriod.company_id == company_id)
                )
            ).scalar_one_or_none()
            if not period_obj:
                return [], None
            stmt = stmt.where(
                Payslip.period_month == period_obj.period_month,
                Payslip.period_year == period_obj.period_year,
            )

        fy_pairs = _parse_fy_pairs(filters.get("financialYear") or filters.get("financial_year"))
        if fy_pairs:
            stmt = stmt.where(or_(*[and_(Payslip.period_month == m, Payslip.period_year == y) for m, y in fy_pairs]))

        if filters.get("month"):
            stmt = stmt.where(Payslip.period_month == int(filters["month"]))
        if filters.get("employeeId"):
            stmt = stmt.where(Payslip.employee_id == uuid.UUID(str(filters["employeeId"])))
        if filters.get("department"):
            stmt = stmt.where(Employee.department == filters["department"])
        if filters.get("costCenter"):
            stmt = stmt.where(Employee.cost_center_id == filters["costCenter"])
        if filters.get("designation"):
            stmt = stmt.where(Employee.designation == filters["designation"])
        if filters.get("paymentStatus"):
            stmt = stmt.where(Payslip.payment_status == str(filters["paymentStatus"]).upper())
        if filters.get("search"):
            s = f"%{str(filters['search']).strip()}%"
            stmt = stmt.where(
                or_(
                    Employee.first_name.ilike(s),
                    Employee.last_name.ilike(s),
                    Employee.employee_id.ilike(s),
                    Employee.department.ilike(s),
                )
            )

        stmt = stmt.order_by(desc(Payslip.period_year), desc(Payslip.period_month), Employee.employee_id)
        rows = list((await session.execute(stmt)).all())
        return rows, period_obj

    @staticmethod
    def _sort_and_paginate(
        rows: list[dict[str, Any]],
        *,
        page: int,
        limit: int,
        sort_by: Optional[str],
        sort_dir: Optional[str],
    ) -> tuple[list[dict[str, Any]], int]:
        total = len(rows)
        if sort_by and rows and sort_by in rows[0]:
            reverse = str(sort_dir or "asc").lower() == "desc"
            rows = sorted(rows, key=lambda r: (r.get(sort_by) is None, r.get(sort_by)), reverse=reverse)
        start = max(0, (page - 1) * limit)
        return rows[start : start + limit], total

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

        norm = cls.REPORT_ALIASES.get(report_key.lower().replace("-", "_"), report_key.lower().replace("-", "_"))
        rows: list[dict[str, Any]] = []
        totals: dict[str, Any] = {}

        if norm == "headcount":
            from calendar import monthrange
            from datetime import date as _date

            today = _date.today()
            period_start: Optional[_date] = None
            period_end: Optional[_date] = None

            raw_start = filters.get("start_date") or filters.get("startDate") or filters.get("from_date")
            raw_end = filters.get("end_date") or filters.get("endDate") or filters.get("to_date")
            if raw_start:
                try:
                    period_start = _date.fromisoformat(str(raw_start)[:10])
                except ValueError:
                    pass
            if raw_end:
                try:
                    period_end = _date.fromisoformat(str(raw_end)[:10])
                except ValueError:
                    pass

            pid = filters.get("periodId") or filters.get("period_id")
            if pid and (period_start is None or period_end is None):
                try:
                    p_uuid = uuid.UUID(str(pid))
                    p_obj = (
                        await session.execute(
                            select(PayrollPeriod).where(
                                PayrollPeriod.id == p_uuid,
                                PayrollPeriod.company_id == company_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if p_obj is not None:
                        period_start = period_start or getattr(p_obj, "start_date", None)
                        period_end = period_end or getattr(p_obj, "end_date", None)
                        if (period_start is None or period_end is None) and getattr(p_obj, "period_year", None) and getattr(p_obj, "period_month", None):
                            yr, mo = int(p_obj.period_year), int(p_obj.period_month)
                            _, last_day = monthrange(yr, mo)
                            period_start = period_start or _date(yr, mo, 1)
                            period_end = period_end or _date(yr, mo, last_day)
                except (ValueError, TypeError):
                    pass

            if period_start is None or period_end is None:
                _, last_day = monthrange(today.year, today.month)
                period_start = period_start or _date(today.year, today.month, 1)
                period_end = period_end or _date(today.year, today.month, last_day)

            emp_stmt = select(Employee).where(Employee.company_id == company_id, Employee.is_deleted == False)  # noqa: E712
            if filters.get("department"):
                emp_stmt = emp_stmt.where(Employee.department == filters["department"])
            if filters.get("costCenter"):
                emp_stmt = emp_stmt.where(Employee.cost_center_id == filters["costCenter"])
            if filters.get("search"):
                s = f"%{str(filters['search']).strip()}%"
                emp_stmt = emp_stmt.where(or_(Employee.first_name.ilike(s), Employee.last_name.ilike(s), Employee.department.ilike(s)))
            emps = (await session.execute(emp_stmt)).scalars().all()
            by_dept: dict[str, dict[str, Any]] = {}
            for e in emps:
                dept = e.department or "Unassigned"
                b = by_dept.setdefault(
                    dept,
                    {
                        "department": dept,
                        "total": 0,
                        "active": 0,
                        "active_headcount": 0,
                        "invited": 0,
                        "terminated": 0,
                        "exited": 0,
                        "opening_headcount": 0,
                        "joiners": 0,
                        "exits": 0,
                        "closing_headcount": 0,
                    },
                )
                b["total"] += 1
                su = str(getattr(e, "status", "") or "").upper()
                esu = str(getattr(e, "employment_status", "") or "").upper()
                is_invited = su in ("INVITED", "PENDING_INVITE")
                is_terminated = su == "TERMINATED" or esu == "TERMINATED"
                is_exited = su == "EXITED" or esu == "EXITED"
                is_sep = is_terminated or is_exited

                if is_invited:
                    b["invited"] += 1
                    continue
                elif is_terminated:
                    b["terminated"] += 1
                elif is_exited:
                    b["exited"] += 1
                elif bool(getattr(e, "is_active", False)) and su == "ACTIVE":
                    b["active"] += 1
                    b["active_headcount"] += 1

                join_d = getattr(e, "joining_date", None)
                if join_d is None:
                    ca = getattr(e, "created_at", None)
                    join_d = ca.date() if ca is not None and hasattr(ca, "date") else None
                exit_d = (
                    getattr(e, "last_working_date", None)
                    or getattr(e, "exit_date", None)
                    or getattr(e, "termination_date", None)
                )

                joined_before = join_d is None or join_d < period_start
                joined_during = join_d is not None and period_start <= join_d <= period_end
                exited_before = is_sep and exit_d is not None and exit_d < period_start
                exited_during = is_sep and ((exit_d is not None and period_start <= exit_d <= period_end) or exit_d is None)

                if joined_before and not exited_before:
                    b["opening_headcount"] += 1
                if joined_during:
                    b["joiners"] += 1
                if exited_during and (joined_before or joined_during) and not exited_before:
                    b["exits"] += 1

            for b in by_dept.values():
                b["closing_headcount"] = max(0, b["opening_headcount"] + b["joiners"] - b["exits"])

            rows = list(by_dept.values())
            opening_total = sum(r["opening_headcount"] for r in rows)
            joiners_total = sum(r["joiners"] for r in rows)
            exits_total = sum(r["exits"] for r in rows)
            closing_total = opening_total + joiners_total - exits_total
            active_total = sum(r["active"] for r in rows)
            totals = {
                "total": sum(r["total"] for r in rows),
                "active": active_total,
                "active_headcount": active_total,
                "invited": sum(r["invited"] for r in rows),
                "terminated": sum(r["terminated"] for r in rows),
                "exited": sum(r["exited"] for r in rows),
                "opening_headcount": opening_total,
                "joiners": joiners_total,
                "exits": exits_total,
                "closing_headcount": closing_total,
                "is_balanced": (opening_total + joiners_total - exits_total == closing_total),
                "period_start": period_start.isoformat(),
                "period_end": period_end.isoformat(),
            }
            paged, total = cls._sort_and_paginate(rows, page=page, limit=limit, sort_by=sort_by, sort_dir=sort_dir)
            return {
                "report_key": norm,
                "total_records": total,
                "totals": totals,
                "opening_headcount": opening_total,
                "joiners": joiners_total,
                "exits": exits_total,
                "closing_headcount": closing_total,
                "active_headcount": active_total,
                "data": paged,
            }

        if norm == "accounting_journal":
            pid = filters.get("periodId") or filters.get("period_id")
            p_uuid = uuid.UUID(str(pid)) if pid else None
            acct = await AccountingService.export_accounting_entries(
                session, period_id=p_uuid, financial_year=filters.get("financialYear"), company_id=company_id
            )
            rows = acct["entries"]
            totals = {
                "total_debits_paise": acct["total_debits_paise"],
                "total_credits_paise": acct["total_credits_paise"],
                "is_balanced": acct["is_balanced"],
            }
            paged, total = cls._sort_and_paginate(rows, page=page, limit=limit, sort_by=sort_by, sort_dir=sort_dir)
            return {"report_key": norm, "total_records": total, "totals": totals, "data": paged}

        paired_rows, period_obj = await cls._load_filtered_payslips(session, company_id, filters)

        if norm == "department_payroll":
            grouped: dict[str, dict[str, Any]] = {}
            for ps, emp in paired_rows:
                dept = emp.department or "Unassigned"
                g = grouped.setdefault(dept, {
                    "department": dept, "employee_count": 0,
                    "gross_earnings": 0.0, "total_deductions": 0.0, "net_pay": 0.0,
                    "employer_pf": 0.0, "employer_esi": 0.0, "total_employer_cost": 0.0,
                })
                g["employee_count"] += 1
                g["gross_earnings"] = round(g["gross_earnings"] + float(ps.gross_earnings or 0), 2)
                g["total_deductions"] = round(g["total_deductions"] + float(ps.total_deductions or 0), 2)
                g["net_pay"] = round(g["net_pay"] + float(ps.net_pay or 0), 2)
                g["employer_pf"] = round(g["employer_pf"] + float(ps.employer_pf or 0), 2)
                g["employer_esi"] = round(g["employer_esi"] + float(ps.employer_esi or 0), 2)
                g["total_employer_cost"] = round(g["gross_earnings"] + g["employer_pf"] + g["employer_esi"], 2)
            rows = list(grouped.values())
        elif norm == "cost_center_payroll":
            grouped_cc: dict[str, dict[str, Any]] = {}
            for ps, emp in paired_rows:
                cc = emp.cost_center_id or "UNASSIGNED"
                g = grouped_cc.setdefault(cc, {
                    "cost_center": cc, "employee_count": 0,
                    "gross_earnings": 0.0, "total_deductions": 0.0, "net_pay": 0.0,
                    "employer_pf": 0.0, "employer_esi": 0.0,
                })
                g["employee_count"] += 1
                g["gross_earnings"] = round(g["gross_earnings"] + float(ps.gross_earnings or 0), 2)
                g["total_deductions"] = round(g["total_deductions"] + float(ps.total_deductions or 0), 2)
                g["net_pay"] = round(g["net_pay"] + float(ps.net_pay or 0), 2)
                g["employer_pf"] = round(g["employer_pf"] + float(ps.employer_pf or 0), 2)
                g["employer_esi"] = round(g["employer_esi"] + float(ps.employer_esi or 0), 2)
            rows = list(grouped_cc.values())
        elif norm == "bank_advice":
            emp_ids = [emp.id for _ps, emp in paired_rows]
            bank_map: dict[uuid.UUID, EmployeeBankAccount] = {}
            if emp_ids:
                bas = (
                    await session.execute(
                        select(EmployeeBankAccount)
                        .where(EmployeeBankAccount.employee_id.in_(emp_ids))
                        .order_by(EmployeeBankAccount.is_primary.desc())
                    )
                ).scalars().all()
                for b in bas:
                    bank_map.setdefault(b.employee_id, b)
            for ps, emp in paired_rows:
                ba = bank_map.get(emp.id)
                rows.append({
                    "payslip_id": str(ps.id),
                    "employee_id": emp.employee_id,
                    "name": f"{emp.first_name} {emp.last_name}".strip(),
                    "department": emp.department,
                    "bank_name": ba.bank_name if ba else "Not configured",
                    "account_number_masked": _mask_acc(ba.account_number if ba else None),
                    "ifsc_code": ba.ifsc_code if ba else "—",
                    "payment_mode": getattr(ps, "payment_mode", None) or getattr(emp, "payment_mode", None) or "NEFT",
                    "payment_reference": getattr(ps, "payment_reference", None) or "",
                    "payment_status": ps.payment_status,
                    "net_pay": float(ps.net_pay or 0),
                })
        elif norm == "payroll_variance":
            by_month: dict[tuple[int, int], dict[str, Any]] = {}
            for ps, _emp in paired_rows:
                k = (ps.period_year, ps.period_month)
                b = by_month.setdefault(k, {
                    "year": ps.period_year, "month": ps.period_month,
                    "period": f"{ps.period_month:02d}/{ps.period_year}",
                    "headcount": 0, "gross_earnings": 0.0, "total_deductions": 0.0, "net_pay": 0.0,
                })
                b["headcount"] += 1
                b["gross_earnings"] = round(b["gross_earnings"] + float(ps.gross_earnings or 0), 2)
                b["total_deductions"] = round(b["total_deductions"] + float(ps.total_deductions or 0), 2)
                b["net_pay"] = round(b["net_pay"] + float(ps.net_pay or 0), 2)
            ordered = [by_month[k] for k in sorted(by_month.keys())]
            prev = None
            for cur in ordered:
                prev_gross = prev["gross_earnings"] if prev else 0.0
                delta = round(cur["gross_earnings"] - prev_gross, 2) if prev else 0.0
                pct = round((delta / prev_gross) * 100, 2) if prev and prev_gross > 0 else 0.0
                cur["previous_gross"] = prev_gross
                cur["variance_amount"] = delta
                cur["variance_percent"] = pct
                cur["headcount_delta"] = (cur["headcount"] - prev["headcount"]) if prev else 0
                prev = cur
            rows = ordered
        elif norm == "ytd_summary":
            by_emp: dict[uuid.UUID, dict[str, Any]] = {}
            for ps, emp in paired_rows:
                b = by_emp.setdefault(emp.id, {
                    "employee_id": emp.employee_id,
                    "name": f"{emp.first_name} {emp.last_name}".strip(),
                    "department": emp.department,
                    "months_count": 0,
                    "ytd_gross": 0.0, "ytd_deductions": 0.0, "ytd_net": 0.0,
                    "ytd_pf": 0.0, "ytd_esi": 0.0, "ytd_pt": 0.0, "ytd_tds": 0.0,
                })
                b["months_count"] += 1
                b["ytd_gross"] = round(b["ytd_gross"] + float(ps.gross_earnings or 0), 2)
                b["ytd_deductions"] = round(b["ytd_deductions"] + float(ps.total_deductions or 0), 2)
                b["ytd_net"] = round(b["ytd_net"] + float(ps.net_pay or 0), 2)
                b["ytd_pf"] = round(b["ytd_pf"] + float(ps.employee_pf or 0), 2)
                b["ytd_esi"] = round(b["ytd_esi"] + float(ps.employee_esi or 0), 2)
                b["ytd_pt"] = round(b["ytd_pt"] + float(ps.professional_tax or 0), 2)
                b["ytd_tds"] = round(b["ytd_tds"] + float(ps.tds or 0), 2)
            rows = list(by_emp.values())
        else:
            # Canonical payroll_register / salary_statement detailed rows
            for ps, emp in paired_rows:
                rows.append({
                    "payslip_id": str(ps.id),
                    "employee_id": emp.employee_id,
                    "name": f"{emp.first_name} {emp.last_name}".strip(),
                    "department": emp.department,
                    "designation": emp.designation,
                    "cost_center": emp.cost_center_id or "UNASSIGNED",
                    "employment_type": emp.employment_type,
                    "period": f"{ps.period_month:02d}/{ps.period_year}",
                    "paid_days": float(ps.paid_days or 0),
                    "lop_days": float(ps.lop_days or 0),
                    "basic": float(ps.basic or 0),
                    "hra": float(ps.hra or 0),
                    "conveyance": float(ps.conveyance or 0),
                    "special_allowance": float(ps.special_allowance or 0),
                    "allowances": float((ps.special_allowance or 0) + (ps.other_allowances_total or 0)),
                    "bonus": float(ps.bonus or 0),
                    "gross_earnings": float(ps.gross_earnings or 0),
                    "pf": float(ps.employee_pf or 0),
                    "employer_pf": float(ps.employer_pf or 0),
                    "esi": float(ps.employee_esi or 0),
                    "employer_esi": float(ps.employer_esi or 0),
                    "pt": float(ps.professional_tax or 0),
                    "tds": float(ps.tds or 0),
                    "total_deductions": float(ps.total_deductions or 0),
                    "net_pay": float(ps.net_pay or 0),
                    "payment_status": ps.payment_status,
                })

        # Reconciled report totals across all unpaginated matching rows
        if paired_rows and norm != "payroll_variance":
            totals = {
                "gross_earnings": round(sum(float(ps.gross_earnings or 0) for ps, _ in paired_rows), 2),
                "total_deductions": round(sum(float(ps.total_deductions or 0) for ps, _ in paired_rows), 2),
                "net_pay": round(sum(float(ps.net_pay or 0) for ps, _ in paired_rows), 2),
                "employer_pf": round(sum(float(ps.employer_pf or 0) for ps, _ in paired_rows), 2),
                "employer_esi": round(sum(float(ps.employer_esi or 0) for ps, _ in paired_rows), 2),
                "record_count": len(paired_rows),
            }

        paged, total = cls._sort_and_paginate(rows, page=page, limit=limit, sort_by=sort_by, sort_dir=sort_dir)
        return {
            "report_key": norm,
            "total_records": total,
            "totals": totals,
            "data": paged,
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

        fmt = str(file_format or "csv").lower().strip()
        if fmt not in {"csv", "xlsx", "pdf"}:
            raise HTTPException(status_code=422, detail="Export format must be csv, xlsx, or pdf.")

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
                file_format=fmt,
                file_name=f"{report_key}_{export_id.hex[:6]}.{fmt}",
                status="PROCESSING",
                filters=filters,
            )
            session.add(export_rec)
            await session.commit()

        data_res = await cls.get_report_data(
            session, report_key, filters, page=1, limit=10000, company_id=company_id
        )
        rows = data_res["data"]

        if fmt == "csv":
            output = io.StringIO()
            if rows:
                headers = list(rows[0].keys())
                writer = csv.DictWriter(output, fieldnames=headers)
                writer.writeheader()
                for r in rows:
                    writer.writerow({k: _safe_csv_cell(v) for k, v in r.items()})
            else:
                output.write("No data available for the given filters.\n")
            export_rec.file_content = output.getvalue()
        elif fmt == "xlsx":
            import base64
            import openpyxl

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = str(report_key)[:31]
            if rows:
                headers = list(rows[0].keys())
                ws.append(headers)
                for r in rows:
                    ws.append([_safe_csv_cell(r.get(h)) if isinstance(r.get(h), str) else r.get(h) for h in headers])
            else:
                ws.append(["No data available for the given filters."])
            bio = io.BytesIO()
            wb.save(bio)
            export_rec.file_content = "BASE64:" + base64.b64encode(bio.getvalue()).decode("ascii")
        elif fmt == "pdf":
            import base64
            from reportlab.lib.pagesizes import landscape, letter
            from reportlab.platypus import SimpleDocTemplate, Table

            bio = io.BytesIO()
            doc = SimpleDocTemplate(bio, pagesize=landscape(letter))
            if rows:
                headers = list(rows[0].keys())[:8]
                table_data = [headers] + [[str(r.get(h, ""))[:24] for h in headers] for r in rows[:200]]
            else:
                table_data = [["No data available for the given filters."]]
            doc.build([Table(table_data)])
            export_rec.file_content = "BASE64:" + base64.b64encode(bio.getvalue()).decode("ascii")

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
        if content.startswith("BASE64:"):
            import base64
            return base64.b64decode(content[7:]), export_rec.file_name
        return content.encode("utf-8"), export_rec.file_name
