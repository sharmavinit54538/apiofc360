"""Service for Employee Compensation, Salary Revisions, and Bulk Imports."""

from __future__ import annotations

import csv
import io
import json
import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, List, Optional

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import asc, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.core.redis_client import redis_client
from app.models.employee import Employee
from app.models.payroll import PayrollAuditLog, PayrollRun, Payslip, SalaryStructure, StatutoryComplianceConfig
from app.models.payroll_models import (
    ArrearLedger,
    Compensation,
    CompensationReconciliationProposal,
    CompensationRevision,
    PayrollPeriod,
)
from app.services.payroll.arrear_service import ArrearService
from app.services.payroll.audit_service import PayrollAuditService
from app.services.payroll.money import as_decimal, round_paise
from app.services.payroll.statutory_service import StatutoryService

logger = logging.getLogger(__name__)


class CompensationService:
    """Business logic for employee compensation packages and revisions."""

    PREVIEW_PREFIX = "payroll:comp_preview:"

    @staticmethod
    async def _require_employee(session: AsyncSession, employee_id: uuid.UUID, company_id: uuid.UUID) -> Employee:
        employee = (await session.execute(select(Employee).where(
            Employee.id == employee_id, Employee.company_id == company_id,
        ))).scalar_one_or_none()
        if employee is None:
            raise HTTPException(status_code=404, detail="Employee not found.")
        return employee

    @classmethod
    async def _backfill_missing_from_salary_structures(
        cls,
        session: AsyncSession,
        company_id: Optional[uuid.UUID] = None,
    ) -> int:
        """Ensure employees with an active SalaryStructure also have an ACTIVE Compensation row."""
        from app.models.payroll import SalaryStructure

        active_comp_emp_subq = select(Compensation.employee_id).where(Compensation.status == "ACTIVE")
        if company_id:
            active_comp_emp_subq = active_comp_emp_subq.where(Compensation.company_id == company_id)

        ss_stmt = (
            select(SalaryStructure)
            .where(
                SalaryStructure.employee_id.isnot(None),
                SalaryStructure.is_active.is_(True),
                SalaryStructure.employee_id.notin_(active_comp_emp_subq),
            )
            .order_by(SalaryStructure.effective_from.desc(), SalaryStructure.created_at.desc())
        )
        if company_id:
            ss_stmt = ss_stmt.where(SalaryStructure.company_id == company_id)

        missing_structures = (await session.execute(ss_stmt)).scalars().all()
        if not missing_structures:
            return 0

        seen_emp_ids: set[uuid.UUID] = set()
        created = 0
        for ss in missing_structures:
            if ss.employee_id is None or ss.employee_id in seen_emp_ids:
                continue
            seen_emp_ids.add(ss.employee_id)
            raw_other = ss.other_allowances if isinstance(ss.other_allowances, dict) else {}
            meta = raw_other.get("_template_meta") if isinstance(raw_other.get("_template_meta"), dict) else {}
            label = meta.get("code") or meta.get("name") or str(ss.id)
            session.add(
                Compensation(
                    company_id=ss.company_id or company_id,
                    employee_id=ss.employee_id,
                    ctc_annual_paise=int((Decimal(str(ss.annual_ctc or 0)) * 100).to_integral_value()),
                    basic_monthly_paise=int((Decimal(str(ss.basic_monthly or 0)) * 100).to_integral_value()),
                    hra_monthly_paise=int((Decimal(str(ss.hra_monthly or 0)) * 100).to_integral_value()),
                    special_allowance_monthly_paise=int((Decimal(str(ss.special_allowance_monthly or 0)) * 100).to_integral_value()),
                    effective_date=ss.effective_from or date.today(),
                    status="ACTIVE",
                    remarks=f"Synced from active salary structure {label}",
                )
            )
            created += 1

        if created:
            await session.commit()
        return created

    @classmethod
    async def list_compensations(
        cls,
        session: AsyncSession,
        company_id: Optional[uuid.UUID] = None,
        page: int = 1,
        limit: int = 20,
        department: Optional[str] = None,
        search: Optional[str] = None,
    ) -> dict[str, Any]:
        try:
            await cls._backfill_missing_from_salary_structures(session, company_id=company_id)
        except Exception:
            await session.rollback()

        stmt = (
            select(Compensation)
            .join(Employee, Compensation.employee_id == Employee.id)
            .where(Compensation.status == "ACTIVE")
        )
        if company_id:
            stmt = stmt.where(Compensation.company_id == company_id, Employee.company_id == company_id)
        if department:
            stmt = stmt.where(Employee.department == department)
        if search:
            stmt = stmt.where(
                or_(
                    Employee.first_name.ilike(f"%{search}%"),
                    Employee.last_name.ilike(f"%{search}%"),
                    Employee.employee_id.ilike(f"%{search}%"),
                )
            )

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await session.execute(count_stmt)).scalar() or 0

        offset = max(0, (page - 1) * limit)
        stmt = stmt.order_by(desc(Compensation.created_at)).offset(offset).limit(limit)
        items = (await session.execute(stmt)).scalars().all()

        return {
            "items": items,
            "total": total,
            "page": page,
            "limit": limit,
        }

    @classmethod
    def resolve_period_compensation_segments(
        cls,
        versions: list[Compensation],
        period_start: date,
        period_end: date,
    ) -> list[tuple[Compensation, date, date, int]]:
        """Resolve non-overlapping effective-dated compensation segments intersecting [period_start, period_end]."""
        usable = [
            c
            for c in versions
            if str(getattr(c, "status", "") or "").upper() in {"ACTIVE", "SCHEDULED", "SUPERSEDED"}
        ]
        if not usable:
            return []

        usable.sort(
            key=lambda c: (
                c.effective_date,
                int(getattr(c, "version_number", 1) or 1),
                str(c.id),
            )
        )

        # Collapse exact duplicate effective_date rows by keeping highest version_number
        deduped: list[Compensation] = []
        for row in usable:
            if deduped and deduped[-1].effective_date == row.effective_date:
                deduped[-1] = row
            else:
                deduped.append(row)

        segments: list[tuple[Compensation, date, date, int]] = []
        for idx, comp in enumerate(deduped):
            start_d = comp.effective_date
            explicit_end = getattr(comp, "effective_to", None)
            if idx + 1 < len(deduped):
                next_end = deduped[idx + 1].effective_date - timedelta(days=1)
                eff_end = min(explicit_end, next_end) if explicit_end else next_end
            else:
                eff_end = explicit_end or date.max

            if eff_end < start_d:
                continue
            seg_start = max(period_start, start_d)
            seg_end = min(period_end, eff_end)
            if seg_start <= seg_end:
                seg_days = (seg_end - seg_start).days + 1
                segments.append((comp, seg_start, seg_end, seg_days))
        return segments

    @classmethod
    async def get_employee_compensation(
        cls,
        session: AsyncSession,
        employee_id: uuid.UUID,
        company_id: uuid.UUID,
        *,
        as_of: Optional[date] = None,
    ) -> Compensation:
        await cls._require_employee(session, employee_id, company_id)
        ref_date = as_of or date.today()
        stmt = (
            select(Compensation)
            .where(
                Compensation.employee_id == employee_id,
                Compensation.company_id == company_id,
                Compensation.status.in_(("ACTIVE", "SCHEDULED", "SUPERSEDED")),
            )
            .order_by(asc(Compensation.effective_date), asc(Compensation.created_at))
        )
        versions = list((await session.execute(stmt)).scalars().all())
        segments = cls.resolve_period_compensation_segments(versions, ref_date, ref_date)
        if segments:
            return segments[-1][0]

        active_stmt = select(Compensation).where(
            Compensation.employee_id == employee_id,
            Compensation.company_id == company_id,
            Compensation.status == "ACTIVE",
            Compensation.effective_date <= ref_date,
        )
        comp = (await session.execute(active_stmt)).scalars().first()
        if not comp:
            raise HTTPException(status_code=404, detail="Active compensation not found.")
        return comp

    @classmethod
    async def get_compensation_history(
        cls, session: AsyncSession, employee_id: uuid.UUID, company_id: uuid.UUID
    ) -> list[Compensation]:
        await cls._require_employee(session, employee_id, company_id)
        stmt = (
            select(Compensation)
            .where(
                Compensation.employee_id == employee_id,
                Compensation.company_id == company_id,
            )
            .order_by(desc(Compensation.effective_date), desc(Compensation.version_number), desc(Compensation.created_at))
        )
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    def _estimate_employer_costs_monthly(
        *,
        basic_monthly_paise: int,
        monthly_gross_paise: int,
        config: Optional[StatutoryComplianceConfig],
        include_gratuity: bool = False,
        is_pf_eligible: bool = True,
    ) -> dict[str, int]:
        pf_enabled = True if config is None else bool(getattr(config, "pf_enabled", True))
        esi_enabled = True if config is None else bool(getattr(config, "esi_enabled", True))
        pf_ceiling_paise = int(
            as_decimal(getattr(config, "pf_wage_ceiling", Decimal("15000.00")) if config else Decimal("15000.00")) * 100
        )
        pf_on_full = bool(getattr(config, "pf_on_full_basic", False)) if config else False
        esi_ceiling_paise = int(
            as_decimal(getattr(config, "esi_wage_ceiling", Decimal("21000.00")) if config else Decimal("21000.00")) * 100
        )
        emp_pf_rate = as_decimal(getattr(config, "employee_pf_rate", Decimal("0.12")) if config else Decimal("0.12"))
        empr_pf_rate = as_decimal(getattr(config, "employer_pf_rate", Decimal("0.12")) if config else Decimal("0.12"))
        eps_rate = as_decimal(getattr(config, "employer_eps_rate", Decimal("0.0833")) if config else Decimal("0.0833"))
        edli_rate = as_decimal(getattr(config, "employer_edli_rate", Decimal("0.005")) if config else Decimal("0.005"))
        admin_rate = as_decimal(getattr(config, "pf_admin_rate", Decimal("0.005")) if config else Decimal("0.005"))
        emp_esi_rate = as_decimal(getattr(config, "employee_esi_rate", Decimal("0.0075")) if config else Decimal("0.0075"))
        empr_esi_rate = as_decimal(getattr(config, "employer_esi_rate", Decimal("0.0325")) if config else Decimal("0.0325"))

        pf_wage = basic_monthly_paise if pf_on_full else min(basic_monthly_paise, pf_ceiling_paise)
        if pf_enabled and is_pf_eligible and basic_monthly_paise > 0:
            employee_pf = round_paise(Decimal(pf_wage) * emp_pf_rate)
            employer_pf_total_statutory = round_paise(Decimal(pf_wage) * empr_pf_rate)
            employer_eps = min(employer_pf_total_statutory, round_paise(Decimal(min(basic_monthly_paise, pf_ceiling_paise)) * eps_rate))
            employer_epf = employer_pf_total_statutory - employer_eps
            employer_edli = round_paise(Decimal(min(basic_monthly_paise, pf_ceiling_paise)) * edli_rate)
            pf_admin = round_paise(Decimal(pf_wage) * admin_rate)
        else:
            employee_pf = employer_eps = employer_epf = employer_edli = pf_admin = 0

        if esi_enabled and 0 < monthly_gross_paise <= esi_ceiling_paise:
            employee_esi = round_paise(Decimal(monthly_gross_paise) * emp_esi_rate)
            employer_esi = round_paise(Decimal(monthly_gross_paise) * empr_esi_rate)
        else:
            employee_esi = employer_esi = 0

        employer_gratuity = round_paise(Decimal(basic_monthly_paise) * Decimal("0.0481")) if include_gratuity else 0
        employer_pf_line = employer_epf + employer_eps + employer_edli + pf_admin
        employer_statutory_monthly = employer_pf_line + employer_esi + employer_gratuity
        return {
            "employee_pf_paise": employee_pf,
            "employee_esi_paise": employee_esi,
            "employer_epf_paise": employer_epf,
            "employer_eps_paise": employer_eps,
            "employer_edli_paise": employer_edli,
            "pf_admin_paise": pf_admin,
            "employer_pf_total_paise": employer_pf_line,
            "employer_esi_paise": employer_esi,
            "employer_gratuity_paise": employer_gratuity,
            "employer_statutory_monthly_paise": employer_statutory_monthly,
        }

    @classmethod
    def solve_ctc_inclusive_split(
        cls,
        *,
        ctc_annual_paise: int,
        config: Optional[StatutoryComplianceConfig] = None,
        is_pf_eligible: bool = True,
    ) -> dict[str, int]:
        """Solve monthly Basic/HRA/Special so Annual Gross + Annual Employer Statutory Cost <= Annual CTC."""
        target_monthly_ctc = ctc_annual_paise // 12
        gross = target_monthly_ctc
        costs: dict[str, int] = {}
        for _ in range(8):
            basic = gross // 2
            hra = basic * 40 // 100
            special = max(0, gross - (basic + hra))
            costs = cls._estimate_employer_costs_monthly(
                basic_monthly_paise=basic,
                monthly_gross_paise=gross,
                config=config,
                include_gratuity=False,
                is_pf_eligible=is_pf_eligible,
            )
            new_gross = max(0, target_monthly_ctc - costs["employer_statutory_monthly_paise"])
            if new_gross == gross:
                break
            gross = new_gross

        basic = gross // 2
        hra = basic * 40 // 100
        special = max(0, gross - (basic + hra))
        costs = cls._estimate_employer_costs_monthly(
            basic_monthly_paise=basic,
            monthly_gross_paise=gross,
            config=config,
            include_gratuity=False,
            is_pf_eligible=is_pf_eligible,
        )
        return {
            "ctc_annual_paise": ctc_annual_paise,
            "annual_gross_paise": gross * 12,
            "monthly_gross_paise": gross,
            "basic_monthly_paise": basic,
            "hra_monthly_paise": hra,
            "special_allowance_monthly_paise": special,
            **costs,
        }

    @classmethod
    async def build_compensation_breakdown(
        cls,
        session: AsyncSession,
        *,
        comp: Compensation,
        company_id: uuid.UUID,
        sal: Optional[SalaryStructure] = None,
    ) -> dict[str, Any]:
        cfg = (
            await session.execute(
                select(StatutoryComplianceConfig).where(
                    StatutoryComplianceConfig.company_id == company_id,
                    StatutoryComplianceConfig.is_active == True,  # noqa: E712
                )
            )
        ).scalars().first()
        emp = (
            await session.execute(select(Employee).where(Employee.id == comp.employee_id))
        ).scalar_one_or_none()
        if sal is None:
            sal = (
                await session.execute(
                    select(SalaryStructure)
                    .where(
                        SalaryStructure.employee_id == comp.employee_id,
                        SalaryStructure.company_id == company_id,
                        SalaryStructure.is_active == True,  # noqa: E712
                    )
                    .order_by(desc(SalaryStructure.effective_from))
                    .limit(1)
                )
            ).scalar_one_or_none()

        conveyance_monthly = round_paise(as_decimal(sal.conveyance_monthly) * 100) if sal and sal.conveyance_monthly else 0
        other_earnings_monthly = conveyance_monthly
        if sal and isinstance(sal.other_allowances, dict):
            for _k, val in sal.other_allowances.items():
                if isinstance(val, dict):
                    val = val.get("monthly", val.get("amount", 0))
                other_earnings_monthly += round_paise(as_decimal(val) * 100)

        basic_monthly = int(comp.basic_monthly_paise or 0)
        hra_monthly = int(comp.hra_monthly_paise or 0)
        special_monthly = int(comp.special_allowance_monthly_paise or 0)
        monthly_gross = basic_monthly + hra_monthly + special_monthly + other_earnings_monthly
        annual_gross = int(getattr(comp, "annual_gross_paise", None) or (monthly_gross * 12))

        costs = cls._estimate_employer_costs_monthly(
            basic_monthly_paise=basic_monthly,
            monthly_gross_paise=monthly_gross,
            config=cfg,
            include_gratuity=False,
            is_pf_eligible=bool(getattr(emp, "is_pf_eligible", True)) if emp else True,
        )
        # Approximate monthly PT using state rule if available
        pt_monthly = 20000 if monthly_gross > 2000000 else (15000 if monthly_gross > 1500000 else 0)
        employee_deductions_monthly = costs["employee_pf_paise"] + costs["employee_esi_paise"] + pt_monthly
        estimated_net_monthly = max(0, monthly_gross - employee_deductions_monthly)

        empr_pf_monthly = int(
            getattr(comp, "employer_pf_monthly_paise", None)
            if getattr(comp, "employer_pf_monthly_paise", None) is not None
            else costs["employer_pf_total_paise"]
        )
        empr_esi_monthly = int(
            getattr(comp, "employer_esi_monthly_paise", None)
            if getattr(comp, "employer_esi_monthly_paise", None) is not None
            else costs["employer_esi_paise"]
        )
        empr_grat_monthly = int(
            getattr(comp, "employer_gratuity_monthly_paise", None)
            if getattr(comp, "employer_gratuity_monthly_paise", None) is not None
            else costs["employer_gratuity_paise"]
        )
        empr_cost_monthly = empr_pf_monthly + empr_esi_monthly + empr_grat_monthly
        total_empr_cost_monthly = monthly_gross + empr_cost_monthly
        total_empr_cost_annual = int(
            getattr(comp, "employer_cost_annual_paise", None) or (total_empr_cost_monthly * 12)
        )
        stored_ctc_annual = int(comp.ctc_annual_paise or 0)
        mode = str(getattr(comp, "ctc_calculation_mode", None) or "LEGACY_GROSS_EQUIVALENT")
        discrepancy_paise = total_empr_cost_annual - stored_ctc_annual
        # Flag if stored CTC matches gross rather than total employer cost when employer cost > 0
        discrepancy_detected = bool(
            empr_cost_monthly > 0 and abs(discrepancy_paise) > 1200 and abs(annual_gross - stored_ctc_annual) <= 1200
        )

        currency = getattr(comp, "currency", "INR") or "INR"
        fx_rate = Decimal(str(getattr(comp, "fx_rate_to_inr", Decimal("1")) or Decimal("1")))
        from app.services.payroll.global_payroll import convert_minor_units

        return {
            "id": str(comp.id),
            "employee_id": str(comp.employee_id),
            "company_id": str(comp.company_id) if comp.company_id else None,
            "salary_structure_id": str(sal.id) if sal else None,
            "effective_date": str(comp.effective_date),
            "effective_to": str(comp.effective_to) if getattr(comp, "effective_to", None) else None,
            "version_number": int(getattr(comp, "version_number", 1) or 1),
            "status": comp.status,
            "remarks": comp.remarks,
            "currency": currency,
            "fx_rate_to_inr": str(fx_rate),
            "ctc_calculation_mode": mode,
            "annual_ctc_paise": stored_ctc_annual,
            "ctc_annual_paise": stored_ctc_annual,
            "ctc_annual_inr": float(Decimal(stored_ctc_annual) / 100 * fx_rate),
            "ctc_annual_inr_paise": convert_minor_units(stored_ctc_annual, fx_rate),
            "annual_gross_paise": annual_gross,
            "monthly_gross_paise": monthly_gross,
            "basic_monthly_paise": basic_monthly,
            "hra_monthly_paise": hra_monthly,
            "special_allowance_monthly_paise": special_monthly,
            "other_earnings_monthly_paise": other_earnings_monthly,
            "conveyance_monthly_paise": conveyance_monthly,
            "ctc_annual_major": stored_ctc_annual / 100.0,
            "basic_monthly_major": basic_monthly / 100.0,
            "hra_monthly_major": hra_monthly / 100.0,
            "special_allowance_monthly_major": special_monthly / 100.0,
            "employee_deductions": {
                "employee_pf_monthly_paise": costs["employee_pf_paise"],
                "employee_esi_monthly_paise": costs["employee_esi_paise"],
                "professional_tax_monthly_paise": pt_monthly,
                "total_monthly_paise": employee_deductions_monthly,
            },
            "employer_contributions": {
                "employer_epf_monthly_paise": costs["employer_epf_paise"],
                "employer_eps_monthly_paise": costs["employer_eps_paise"],
                "employer_edli_monthly_paise": costs["employer_edli_paise"],
                "pf_admin_charges_monthly_paise": costs["pf_admin_paise"],
                "employer_pf_total_monthly_paise": empr_pf_monthly,
                "employer_esi_monthly_paise": empr_esi_monthly,
                "employer_gratuity_monthly_paise": empr_grat_monthly,
                "total_employer_statutory_monthly_paise": empr_cost_monthly,
                "total_employer_statutory_annual_paise": empr_cost_monthly * 12,
            },
            "employer_cost_monthly_paise": total_empr_cost_monthly,
            "employer_cost_annual_paise": total_empr_cost_annual,
            "estimated_net_pay_monthly_paise": estimated_net_monthly,
            "discrepancy_detected": discrepancy_detected,
            "discrepancy_annual_paise": discrepancy_paise,
            "discrepancy_explanation": (
                f"Stored CTC ({stored_ctc_annual / 100:,.2f}) represents Gross Salary; adding employer statutory cost ({(empr_cost_monthly * 12) / 100:,.2f}/yr) results in {total_empr_cost_annual / 100:,.2f}/yr total company cost."
                if discrepancy_detected
                else None
            ),
            "created_at": comp.created_at.isoformat() if comp.created_at else None,
        }

    @classmethod
    async def assign_or_update_compensation(
        cls,
        session: AsyncSession,
        employee_id: uuid.UUID,
        ctc_annual_paise: int,
        company_id: uuid.UUID,
        basic_monthly_paise: Optional[int] = None,
        hra_monthly_paise: Optional[int] = None,
        special_allowance_monthly_paise: Optional[int] = None,
        effective_date: Optional[date] = None,
        remarks: Optional[str] = None,
        currency: Optional[str] = None,
        fx_rate_to_inr: Optional[Decimal | str | float] = None,
        ctc_calculation_mode: Optional[str] = None,
        allow_same_day_supersede: bool = False,
    ) -> Compensation:
        from app.services.payroll.global_payroll import normalize_currency, positive_fx_rate
        emp = await cls._require_employee(session, employee_id, company_id)
        cfg = (
            await session.execute(
                select(StatutoryComplianceConfig).where(
                    StatutoryComplianceConfig.company_id == company_id,
                    StatutoryComplianceConfig.is_active == True,  # noqa: E712
                )
            )
        ).scalars().first()
        versions = list(
            (
                await session.execute(
                    select(Compensation)
                    .where(
                        Compensation.employee_id == employee_id,
                        Compensation.company_id == company_id,
                        Compensation.status.in_(("ACTIVE", "SCHEDULED", "SUPERSEDED")),
                    )
                    .order_by(asc(Compensation.effective_date), asc(Compensation.created_at))
                )
            ).scalars().all()
        )
        curr_active = next((c for c in reversed(versions) if c.status == "ACTIVE"), None)
        try:
            previous_currency = getattr(curr_active, "currency", "INR") if curr_active else "INR"
            target_currency = normalize_currency(currency or previous_currency)
            if fx_rate_to_inr is not None:
                target_fx = positive_fx_rate(fx_rate_to_inr)
            elif curr_active is not None and target_currency == previous_currency:
                target_fx = positive_fx_rate(getattr(curr_active, "fx_rate_to_inr", 1))
            elif target_currency == "INR":
                target_fx = Decimal("1")
            else:
                raise ValueError("An explicit FX rate to INR is required when assigning non-INR compensation.")
            if target_currency == "INR" and target_fx != Decimal("1"):
                raise ValueError("INR compensation must use an FX rate of 1.")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if isinstance(ctc_annual_paise, bool) or not isinstance(ctc_annual_paise, int) or ctc_annual_paise < 0:
            raise HTTPException(status_code=422, detail="Annual CTC must be a non-negative integer number of paise.")
        mode = str(ctc_calculation_mode or "LEGACY_GROSS_EQUIVALENT").strip().upper()
        if mode not in {"LEGACY_GROSS_EQUIVALENT", "CTC_INCLUSIVE"}:
            raise HTTPException(status_code=422, detail="ctc_calculation_mode must be LEGACY_GROSS_EQUIVALENT or CTC_INCLUSIVE.")

        monthly_ctc = ctc_annual_paise // 12
        if mode == "CTC_INCLUSIVE" and basic_monthly_paise is None and hra_monthly_paise is None and special_allowance_monthly_paise is None:
            solved = cls.solve_ctc_inclusive_split(
                ctc_annual_paise=ctc_annual_paise,
                config=cfg,
                is_pf_eligible=bool(getattr(emp, "is_pf_eligible", True)),
            )
            basic = solved["basic_monthly_paise"]
            hra = solved["hra_monthly_paise"]
            special = solved["special_allowance_monthly_paise"]
            costs = solved
        else:
            basic = basic_monthly_paise if basic_monthly_paise is not None else monthly_ctc // 2
            hra = hra_monthly_paise if hra_monthly_paise is not None else basic * 40 // 100
            special = special_allowance_monthly_paise if special_allowance_monthly_paise is not None else max(0, monthly_ctc - (basic + hra))
            if min(basic, hra, special) < 0 or basic + hra + special > monthly_ctc:
                raise HTTPException(status_code=422, detail="Compensation components exceed the monthly CTC allocation.")
            costs = cls._estimate_employer_costs_monthly(
                basic_monthly_paise=basic,
                monthly_gross_paise=basic + hra + special,
                config=cfg,
                include_gratuity=False,
                is_pf_eligible=bool(getattr(emp, "is_pf_eligible", True)),
            )
        eff_date = effective_date or date.today()
        today = date.today()

        next_ver = max((int(getattr(v, "version_number", 1) or 1) for v in versions), default=0) + 1
        target_status = "SCHEDULED" if eff_date > today else "ACTIVE"

        for existing in versions:
            if existing.effective_date == eff_date and existing.status in {"ACTIVE", "SCHEDULED"}:
                if allow_same_day_supersede:
                    existing.effective_to = eff_date
                    existing.status = "SUPERSEDED"
                    continue
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Overlapping compensation version already exists effective {eff_date}.",
                )
            if existing.effective_date < eff_date and (existing.effective_to is None or existing.effective_to >= eff_date):
                existing.effective_to = eff_date - timedelta(days=1)
                if target_status == "ACTIVE" and existing.status == "ACTIVE":
                    existing.status = "SUPERSEDED"

        later_versions = [v for v in versions if v.effective_date > eff_date and v.status in {"ACTIVE", "SCHEDULED"}]
        eff_to = min(v.effective_date for v in later_versions) - timedelta(days=1) if later_versions else None
        if later_versions and target_status == "ACTIVE" and later_versions[0].effective_date <= today:
            target_status = "SUPERSEDED"

        monthly_gross = basic + hra + special
        empr_cost_annual = (monthly_gross + costs["employer_statutory_monthly_paise"]) * 12
        new_comp = Compensation(
            id=uuid.uuid4(),
            employee_id=employee_id,
            company_id=emp.company_id,
            ctc_annual_paise=ctc_annual_paise,
            basic_monthly_paise=basic,
            hra_monthly_paise=hra,
            special_allowance_monthly_paise=special,
            ctc_calculation_mode=mode,
            annual_gross_paise=monthly_gross * 12,
            employer_cost_annual_paise=empr_cost_annual,
            employer_pf_monthly_paise=costs["employer_pf_total_paise"],
            employer_esi_monthly_paise=costs["employer_esi_paise"],
            employer_gratuity_monthly_paise=costs["employer_gratuity_paise"],
            currency=target_currency,
            fx_rate_to_inr=target_fx,
            effective_date=eff_date,
            effective_to=eff_to,
            version_number=next_ver,
            status=target_status,
            remarks=remarks,
        )
        session.add(new_comp)
        await session.commit()
        await session.refresh(new_comp)
        return new_comp

    @classmethod
    async def create_compensation_revision(
        cls,
        session: AsyncSession,
        employee_id: uuid.UUID,
        new_ctc_annual_paise: int,
        effective_date: date,
        reason: str,
        company_id: uuid.UUID,
        notes: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
    ) -> CompensationRevision:
        await cls._require_employee(session, employee_id, company_id)
        existing_pending = (
            await session.execute(
                select(CompensationRevision).where(
                    CompensationRevision.employee_id == employee_id,
                    CompensationRevision.company_id == company_id,
                    CompensationRevision.effective_date == effective_date,
                    CompensationRevision.status == "PENDING",
                )
            )
        ).scalar_one_or_none()
        if existing_pending is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A pending compensation revision already exists for effective date {effective_date}.",
            )

        versions = list(
            (
                await session.execute(
                    select(Compensation).where(
                        Compensation.employee_id == employee_id,
                        Compensation.company_id == company_id,
                        Compensation.status.in_(("ACTIVE", "SCHEDULED")),
                    )
                )
            ).scalars().all()
        )
        segments = cls.resolve_period_compensation_segments(versions, effective_date, effective_date)
        curr_comp = segments[-1][0] if segments else next((c for c in versions if c.status == "ACTIVE"), None)
        current_ctc = curr_comp.ctc_annual_paise if curr_comp else 0

        revision = CompensationRevision(
            id=uuid.uuid4(),
            employee_id=employee_id,
            company_id=company_id,
            current_ctc_annual_paise=current_ctc,
            new_ctc_annual_paise=new_ctc_annual_paise,
            effective_date=effective_date,
            reason=reason,
            notes=notes,
            status="PENDING",
            created_by=user_id,
        )
        session.add(revision)
        await session.commit()
        await session.refresh(revision)

        await PayrollAuditService.log_event(
            session=session,
            entity_type="CompensationRevision",
            entity_id=revision.id,
            action="CREATE",
            company_id=revision.company_id,
            actor_id=user_id,
            before_status=None,
            after_status="PENDING",
            reason=reason,
        )
        return revision

    @classmethod
    async def approve_compensation_revision(
        cls,
        session: AsyncSession,
        revision_id: uuid.UUID,
        company_id: uuid.UUID,
        remarks: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> CompensationRevision:
        stmt = select(CompensationRevision).where(
            CompensationRevision.id == revision_id,
            CompensationRevision.company_id == company_id,
        )
        revision = (await session.execute(stmt)).scalar_one_or_none()
        if not revision:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Compensation revision '{revision_id}' not found.",
            )
        await cls._require_employee(session, revision.employee_id, company_id)
        if revision.status != "PENDING":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Revision cannot be approved in '{revision.status}' state.",
            )

        # Enforce maker-checker (P-10)
        from app.api.payroll.permissions import enforce_maker_checker

        maker_ids: list[uuid.UUID] = []
        if getattr(revision, "created_by", None):
            maker_ids.append(revision.created_by)
        else:
            create_log = (
                await session.execute(
                    select(PayrollAuditLog)
                    .where(
                        PayrollAuditLog.entity_type == "CompensationRevision",
                        PayrollAuditLog.entity_id == revision.id,
                        PayrollAuditLog.action == "CREATE",
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if create_log and create_log.actor_id:
                maker_ids.append(create_log.actor_id)

        await enforce_maker_checker(
            session,
            entity_type="CompensationRevision",
            entity_id=revision.id,
            company_id=company_id,
            maker_ids=maker_ids,
            approver_id=user_id,
            actor_role=user_role,
            action="APPROVE",
            before_status=revision.status,
            reason=remarks or "Approve salary revision",
        )

        # Load all compensation versions to prevent overlapping periods & preserve history
        versions = list(
            (
                await session.execute(
                    select(Compensation)
                    .where(
                        Compensation.employee_id == revision.employee_id,
                        Compensation.company_id == company_id,
                        Compensation.status.in_(("ACTIVE", "SCHEDULED", "SUPERSEDED")),
                    )
                    .order_by(asc(Compensation.effective_date), asc(Compensation.created_at))
                )
            ).scalars().all()
        )
        if any(
            v.effective_date == revision.effective_date and v.status in {"ACTIVE", "SCHEDULED"}
            for v in versions
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"An active or scheduled compensation already starts on {revision.effective_date}.",
            )

        old_status = revision.status
        today = date.today()
        is_future_effective = revision.effective_date > today

        revision.status = "APPROVED"
        revision.approved_by = user_id
        revision.approved_at = datetime.now(timezone.utc)
        revision.remarks = remarks

        next_ver = max((int(getattr(v, "version_number", 1) or 1) for v in versions), default=0) + 1

        # Close open range of prior version(s) without overwriting currently active pay if future-effective
        prior_candidates = [v for v in versions if v.effective_date < revision.effective_date]
        for prev in prior_candidates:
            if prev.effective_to is None or prev.effective_to >= revision.effective_date:
                prev.effective_to = revision.effective_date - timedelta(days=1)
            if not is_future_effective and prev.status == "ACTIVE":
                prev.status = "SUPERSEDED"

        later_candidates = [v for v in versions if v.effective_date > revision.effective_date and v.status in {"ACTIVE", "SCHEDULED"}]
        eff_to = min(v.effective_date for v in later_candidates) - timedelta(days=1) if later_candidates else None

        new_monthly_ctc = revision.new_ctc_annual_paise // 12
        basic_paise = new_monthly_ctc // 2
        hra_paise = basic_paise * 40 // 100
        special_paise = max(0, new_monthly_ctc - (basic_paise + hra_paise))

        new_comp_status = "SCHEDULED" if is_future_effective else "ACTIVE"
        new_comp = Compensation(
            id=uuid.uuid4(),
            employee_id=revision.employee_id,
            company_id=revision.company_id,
            ctc_annual_paise=revision.new_ctc_annual_paise,
            basic_monthly_paise=basic_paise,
            hra_monthly_paise=hra_paise,
            special_allowance_monthly_paise=special_paise,
            effective_date=revision.effective_date,
            effective_to=eff_to,
            version_number=next_ver,
            revision_id=revision.id,
            status=new_comp_status,
            remarks=remarks or f"Revision applied from request {revision.id}",
        )
        session.add(new_comp)

        # P-08 Retrospective revisions: compute arrear delta on ALREADY FINALIZED/PAID runs
        # without ever mutating finalized historical payslips!
        retro_arrear_paise = 0
        if revision.effective_date < today:
            finalized_runs = (
                await session.execute(
                    select(PayrollRun, Payslip)
                    .join(Payslip, Payslip.payroll_run_id == PayrollRun.id)
                    .where(
                        PayrollRun.company_id == company_id,
                        Payslip.employee_id == revision.employee_id,
                        PayrollRun.status.in_(("APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID")),
                    )
                )
            ).all()
            import calendar
            total_delta_paise = 0
            covered_run_ids: list[str] = []
            for f_run, _ps in finalized_runs:
                last_day = calendar.monthrange(f_run.period_year, f_run.period_month)[1]
                p_start = date(f_run.period_year, f_run.period_month, 1)
                p_end = date(f_run.period_year, f_run.period_month, last_day)
                if p_end < revision.effective_date:
                    continue
                ov_start = max(p_start, revision.effective_date)
                ov_end = min(p_end, eff_to or date.max)
                if ov_start <= ov_end:
                    overlap_days = (ov_end - ov_start).days + 1
                    period_days = (p_end - p_start).days + 1
                    old_monthly_paise = revision.current_ctc_annual_paise // 12
                    monthly_diff = new_monthly_ctc - old_monthly_paise
                    if monthly_diff != 0:
                        seg_delta = round_paise(Decimal(monthly_diff) * Decimal(overlap_days) / Decimal(period_days))
                        total_delta_paise += seg_delta
                        covered_run_ids.append(str(f_run.id))
            if total_delta_paise != 0:
                retro_arrear_paise = total_delta_paise
                await ArrearService.create_arrear(
                    session,
                    employee_id=revision.employee_id,
                    company_id=company_id,
                    arrear_type="SALARY_REVISION",
                    amount_paise=total_delta_paise,
                    calculation_json={
                        "revision_id": str(revision.id),
                        "effective_date": revision.effective_date.isoformat(),
                        "old_ctc_annual_paise": revision.current_ctc_annual_paise,
                        "new_ctc_annual_paise": revision.new_ctc_annual_paise,
                        "covered_run_ids": covered_run_ids,
                    },
                    created_by=user_id,
                )

        await PayrollAuditService.log_event(
            session=session,
            entity_type="CompensationRevision",
            entity_id=revision.id,
            action="APPROVE",
            company_id=revision.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="APPROVED",
            reason=remarks or "Approved revision",
            extra_data={
                "effective_date": revision.effective_date.isoformat(),
                "compensation_status": new_comp_status,
                "retro_arrear_paise": retro_arrear_paise,
            },
        )
        await session.commit()
        await session.refresh(revision)
        return revision

    @classmethod
    async def reject_compensation_revision(
        cls,
        session: AsyncSession,
        revision_id: uuid.UUID,
        company_id: uuid.UUID,
        reason: str,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> CompensationRevision:
        stmt = select(CompensationRevision).where(CompensationRevision.id == revision_id, CompensationRevision.company_id == company_id)
        revision = (await session.execute(stmt)).scalar_one_or_none()
        if not revision:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Compensation revision '{revision_id}' not found.",
            )
        await cls._require_employee(session, revision.employee_id, company_id)
        if revision.status != "PENDING":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Revision cannot be rejected in '{revision.status}' state.",
            )

        old_status = revision.status
        revision.status = "REJECTED"
        revision.rejected_by = user_id
        revision.rejected_at = datetime.now()
        revision.rejection_reason = reason

        await PayrollAuditService.log_event(
            session=session,
            entity_type="CompensationRevision",
            entity_id=revision.id,
            action="REJECT",
            company_id=revision.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="REJECTED",
            reason=reason,
        )
        await session.commit()
        await session.refresh(revision)
        return revision

    @classmethod
    async def preview_bulk_import(
        cls, session: AsyncSession, file: UploadFile, company_id: Optional[uuid.UUID] = None
    ) -> dict[str, Any]:
        content = await file.read()
        text_stream = io.StringIO(content.decode("utf-8-sig", errors="ignore"))
        reader = csv.DictReader(text_stream)

        rows = []
        valid_rows = []
        row_num = 1
        for r in reader:
            emp_id_str = r.get("employeeId") or r.get("employee_id") or r.get("Employee ID") or ""
            ctc_str = r.get("ctcAnnualPaise") or r.get("ctc_annual_paise") or r.get("annual_ctc") or r.get("CTC") or ""

            errors = []
            parsed_emp_id = None
            if not emp_id_str.strip():
                errors.append("Missing employeeId")
            else:
                try:
                    parsed_emp_id = uuid.UUID(emp_id_str.strip())
                    emp_exists = (
                        await session.execute(
                            select(Employee)
                            .options(load_only(Employee.id, Employee.company_id))
                            .where(Employee.id == parsed_emp_id, Employee.company_id == company_id)
                        )
                    ).scalar_one_or_none()
                    if not emp_exists:
                        errors.append(f"Employee '{emp_id_str}' does not exist")
                except ValueError:
                    errors.append(f"Invalid UUID for employeeId: '{emp_id_str}'")

            parsed_ctc = 0
            if not ctc_str.strip():
                errors.append("Missing CTC")
            else:
                try:
                    amount = as_decimal(ctc_str.strip())
                    if amount != amount.to_integral_value():
                        raise ValueError("CTC must be an integer number of paise")
                    parsed_ctc = int(amount)
                    if parsed_ctc <= 0:
                        errors.append("CTC must be greater than zero")
                except ValueError:
                    errors.append(f"Invalid integer CTC: '{ctc_str}'")

            is_valid = len(errors) == 0
            row_data = {
                "row_number": row_num,
                "employee_id": str(parsed_emp_id) if parsed_emp_id else emp_id_str,
                "ctc_annual_paise": parsed_ctc,
                "is_valid": is_valid,
                "errors": errors,
            }
            rows.append(row_data)
            if is_valid:
                valid_rows.append({
                    "employee_id": str(parsed_emp_id),
                    "ctc_annual_paise": parsed_ctc,
                })
            row_num += 1

        preview_token = f"tok_{uuid.uuid4().hex[:16]}"
        cache_data = {
            "company_id": str(company_id) if company_id else None,
            "valid_rows": valid_rows,
        }
        await redis_client.set(
            f"{cls.PREVIEW_PREFIX}{preview_token}",
            json.dumps(cache_data),
            ttl_seconds=1800,  # 30 mins TTL
        )

        return {
            "previewToken": preview_token,
            "total_rows": len(rows),
            "valid_rows": len(valid_rows),
            "invalid_rows": len(rows) - len(valid_rows),
            "rows": rows,
        }

    @classmethod
    async def apply_bulk_import(
        cls,
        session: AsyncSession,
        preview_token: str,
        company_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
    ) -> dict[str, Any]:
        cached = await redis_client.get(f"{cls.PREVIEW_PREFIX}{preview_token}")
        if not cached:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Preview token has expired or is invalid. Please upload the file again to preview.",
            )

        data = json.loads(cached)
        if company_id is None or data.get("company_id") != str(company_id):
            raise HTTPException(status_code=404, detail="Preview token not found.")
        valid_rows = data.get("valid_rows", [])

        # Validate every row before changing any existing compensation.
        for item in valid_rows:
            await cls._require_employee(session, uuid.UUID(item["employee_id"]), company_id)

        applied_count = 0
        today = date.today()
        for item in valid_rows:
            emp_id = uuid.UUID(item["employee_id"])
            ctc_paise = int(item["ctc_annual_paise"])

            versions = list(
                (
                    await session.execute(
                        select(Compensation)
                        .where(Compensation.employee_id == emp_id, Compensation.company_id == company_id)
                        .order_by(asc(Compensation.effective_date), asc(Compensation.created_at))
                    )
                ).scalars().all()
            )
            next_ver = max((int(getattr(v, "version_number", 1) or 1) for v in versions), default=0) + 1
            for curr in versions:
                if curr.status == "ACTIVE" and curr.effective_date <= today:
                    curr.status = "SUPERSEDED"
                    if curr.effective_to is None or curr.effective_to >= today:
                        curr.effective_to = today - timedelta(days=1)

            basic_paise = (ctc_paise // 12) // 2
            hra_paise = basic_paise * 40 // 100
            special_paise = max(0, (ctc_paise // 12) - (basic_paise + hra_paise))

            new_comp = Compensation(
                id=uuid.uuid4(),
                employee_id=emp_id,
                company_id=company_id,
                ctc_annual_paise=ctc_paise,
                basic_monthly_paise=basic_paise,
                hra_monthly_paise=hra_paise,
                special_allowance_monthly_paise=special_paise,
                effective_date=today,
                version_number=next_ver,
                status="ACTIVE",
                remarks="Applied via bulk import",
            )
            session.add(new_comp)
            applied_count += 1

        await session.commit()
        # Invalidate token
        await redis_client.delete(f"{cls.PREVIEW_PREFIX}{preview_token}")

        return {
            "message": f"Successfully applied compensation for {applied_count} employees.",
            "applied_count": applied_count,
        }

    @classmethod
    async def preview_ctc_reconciliation(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        employee_id: Optional[uuid.UUID] = None,
    ) -> dict[str, Any]:
        stmt = select(Compensation).where(
            Compensation.company_id == company_id,
            Compensation.status == "ACTIVE",
        )
        if employee_id is not None:
            await cls._require_employee(session, employee_id, company_id)
            stmt = stmt.where(Compensation.employee_id == employee_id)
        comps = (await session.execute(stmt)).scalars().all()
        items: list[dict[str, Any]] = []
        for comp in comps:
            bd = await cls.build_compensation_breakdown(session, comp=comp, company_id=company_id)
            if bd["discrepancy_detected"] or employee_id is not None:
                items.append(bd)
        return {
            "total_evaluated": len(comps),
            "discrepancies_found": sum(1 for i in items if i["discrepancy_detected"]),
            "items": items,
        }

    @classmethod
    async def create_reconciliation_proposal(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        employee_id: uuid.UUID,
        strategy: str,
        reason: str,
        effective_date: Optional[date] = None,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
    ) -> CompensationReconciliationProposal:
        strategy_clean = str(strategy).strip().upper()
        if strategy_clean not in {"RECLASSIFY_CTC_TO_TOTAL_COST", "REBALANCE_GROSS_TO_FIT_CTC"}:
            raise HTTPException(
                status_code=422,
                detail="strategy must be RECLASSIFY_CTC_TO_TOTAL_COST or REBALANCE_GROSS_TO_FIT_CTC.",
            )
        comp = await cls.get_employee_compensation(session, employee_id=employee_id, company_id=company_id)
        bd = await cls.build_compensation_breakdown(session, comp=comp, company_id=company_id)
        cfg = (
            await session.execute(
                select(StatutoryComplianceConfig).where(
                    StatutoryComplianceConfig.company_id == company_id,
                    StatutoryComplianceConfig.is_active == True,  # noqa: E712
                )
            )
        ).scalars().first()

        if strategy_clean == "RECLASSIFY_CTC_TO_TOTAL_COST":
            proposed_ctc_annual = bd["employer_cost_annual_paise"]
            proposed_monthly_gross = bd["monthly_gross_paise"]
        else:
            solved = cls.solve_ctc_inclusive_split(
                ctc_annual_paise=int(comp.ctc_annual_paise),
                config=cfg,
            )
            proposed_ctc_annual = int(comp.ctc_annual_paise)
            proposed_monthly_gross = solved["monthly_gross_paise"]

        proposal = CompensationReconciliationProposal(
            id=uuid.uuid4(),
            company_id=company_id,
            employee_id=employee_id,
            compensation_id=comp.id,
            current_stored_ctc_paise=int(comp.ctc_annual_paise),
            current_monthly_gross_paise=bd["monthly_gross_paise"],
            current_employer_cost_annual_paise=bd["employer_contributions"]["total_employer_statutory_annual_paise"],
            projected_total_cost_annual_paise=bd["employer_cost_annual_paise"],
            proposed_ctc_annual_paise=proposed_ctc_annual,
            proposed_monthly_gross_paise=proposed_monthly_gross,
            proposed_mode="CTC_INCLUSIVE",
            strategy=strategy_clean,
            effective_date=effective_date or date.today(),
            status="PENDING",
            reason=reason.strip(),
            created_by=actor_id,
        )
        session.add(proposal)
        await PayrollAuditService.log_event(
            session=session,
            entity_type="CompensationReconciliationProposal",
            entity_id=proposal.id,
            action="CREATE",
            company_id=company_id,
            actor_id=actor_id,
            actor_role=actor_role,
            after_status="PENDING",
            reason=reason,
            extra_data={"employee_id": str(employee_id), "strategy": strategy_clean},
        )
        await session.commit()
        await session.refresh(proposal)
        return proposal

    @classmethod
    async def list_reconciliation_proposals(
        cls, session: AsyncSession, *, company_id: uuid.UUID, status_filter: Optional[str] = None
    ) -> list[CompensationReconciliationProposal]:
        stmt = select(CompensationReconciliationProposal).where(
            CompensationReconciliationProposal.company_id == company_id
        )
        if status_filter:
            stmt = stmt.where(CompensationReconciliationProposal.status == status_filter.upper())
        stmt = stmt.order_by(desc(CompensationReconciliationProposal.created_at))
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def approve_reconciliation_proposal(
        cls,
        session: AsyncSession,
        *,
        proposal_id: uuid.UUID,
        company_id: uuid.UUID,
        actor_id: Optional[uuid.UUID],
        actor_role: Optional[str] = None,
    ) -> CompensationReconciliationProposal:
        from app.api.payroll.permissions import enforce_maker_checker
        proposal = (
            await session.execute(
                select(CompensationReconciliationProposal).where(
                    CompensationReconciliationProposal.id == proposal_id,
                    CompensationReconciliationProposal.company_id == company_id,
                )
            )
        ).scalar_one_or_none()
        if not proposal:
            raise HTTPException(status_code=404, detail="Reconciliation proposal not found.")
        if proposal.status != "PENDING":
            raise HTTPException(status_code=409, detail=f"Proposal in '{proposal.status}' state cannot be approved.")

        maker_ids = [proposal.created_by] if proposal.created_by else []
        await enforce_maker_checker(
            session,
            entity_type="CompensationReconciliationProposal",
            entity_id=proposal.id,
            company_id=company_id,
            maker_ids=maker_ids,
            approver_id=actor_id,
            actor_role=actor_role,
            action="APPROVE",
            before_status="PENDING",
            reason=proposal.reason,
        )

        # Create a new effective-dated version instead of rewriting history
        curr_comp = await cls.get_employee_compensation(session, employee_id=proposal.employee_id, company_id=company_id)
        if proposal.strategy == "RECLASSIFY_CTC_TO_TOTAL_COST":
            new_comp = await cls.assign_or_update_compensation(
                session=session,
                employee_id=proposal.employee_id,
                company_id=company_id,
                ctc_annual_paise=proposal.proposed_ctc_annual_paise,
                basic_monthly_paise=int(curr_comp.basic_monthly_paise),
                hra_monthly_paise=int(curr_comp.hra_monthly_paise),
                special_allowance_monthly_paise=int(curr_comp.special_allowance_monthly_paise),
                effective_date=proposal.effective_date if proposal.effective_date > curr_comp.effective_date else date.today(),
                remarks=f"CTC reconciliation ({proposal.strategy}): {proposal.reason}",
                ctc_calculation_mode="CTC_INCLUSIVE",
                allow_same_day_supersede=True,
            )
        else:
            new_comp = await cls.assign_or_update_compensation(
                session=session,
                employee_id=proposal.employee_id,
                company_id=company_id,
                ctc_annual_paise=proposal.proposed_ctc_annual_paise,
                effective_date=proposal.effective_date if proposal.effective_date > curr_comp.effective_date else date.today(),
                remarks=f"CTC reconciliation ({proposal.strategy}): {proposal.reason}",
                ctc_calculation_mode="CTC_INCLUSIVE",
                allow_same_day_supersede=True,
            )

        now = datetime.now(timezone.utc)
        proposal.status = "APPLIED"
        proposal.approved_by = actor_id
        proposal.approved_at = now
        proposal.applied_by = actor_id
        proposal.applied_at = now
        proposal.applied_compensation_id = new_comp.id

        await PayrollAuditService.log_event(
            session=session,
            entity_type="CompensationReconciliationProposal",
            entity_id=proposal.id,
            action="APPROVE_AND_APPLY",
            company_id=company_id,
            actor_id=actor_id,
            actor_role=actor_role,
            before_status="PENDING",
            after_status="APPLIED",
            reason=proposal.reason,
            extra_data={"new_compensation_id": str(new_comp.id)},
        )
        await session.commit()
        await session.refresh(proposal)
        return proposal

    @classmethod
    async def reject_reconciliation_proposal(
        cls,
        session: AsyncSession,
        *,
        proposal_id: uuid.UUID,
        company_id: uuid.UUID,
        reason: str,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
    ) -> CompensationReconciliationProposal:
        proposal = (
            await session.execute(
                select(CompensationReconciliationProposal).where(
                    CompensationReconciliationProposal.id == proposal_id,
                    CompensationReconciliationProposal.company_id == company_id,
                )
            )
        ).scalar_one_or_none()
        if not proposal:
            raise HTTPException(status_code=404, detail="Reconciliation proposal not found.")
        if proposal.status != "PENDING":
            raise HTTPException(status_code=409, detail=f"Proposal in '{proposal.status}' state cannot be rejected.")
        proposal.status = "REJECTED"
        proposal.rejected_by = actor_id
        proposal.rejected_at = datetime.now(timezone.utc)
        proposal.rejection_reason = reason
        await PayrollAuditService.log_event(
            session=session,
            entity_type="CompensationReconciliationProposal",
            entity_id=proposal.id,
            action="REJECT",
            company_id=company_id,
            actor_id=actor_id,
            actor_role=actor_role,
            before_status="PENDING",
            after_status="REJECTED",
            reason=reason,
        )
        await session.commit()
        await session.refresh(proposal)
        return proposal
