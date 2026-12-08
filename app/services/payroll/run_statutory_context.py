"""Shared statutory context & FY/half-yearly income projection helpers for PayrollRunService."""

from __future__ import annotations

import calendar
import uuid
from datetime import date
from typing import Any, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.payroll.bulk_membership import bulk_membership
from app.models.company import Branch, EmployeeEntityTransfer, LegalEntity
from app.models.payroll import Payslip
from app.models.payroll_compliance import StateStatutoryRule
from app.models.payroll_models import Compensation, EmployeeYTDSalary
from app.services.payroll.money import as_decimal
from app.services.payroll.statutory_service import StatutoryService


def half_year_pairs_for_period(period_month: int, period_year: int) -> tuple[list[tuple[int, int]], list[tuple[int, int]], int]:
    """Return (all_pairs, elapsed_pairs_before_current, remaining_months_including_current)."""
    m = int(period_month)
    y = int(period_year)
    if 4 <= m <= 9:
        all_pairs = [(mm, y) for mm in range(4, 10)]
        idx = m - 4
    else:
        fy_start_y = y if m >= 10 else y - 1
        all_pairs = [(mm, fy_start_y) for mm in (10, 11, 12)] + [(mm, fy_start_y + 1) for mm in (1, 2, 3)]
        idx = (m - 10) if m >= 10 else (m + 2)
    return all_pairs, all_pairs[:idx], len(all_pairs) - idx


def comp_monthly_fixed_gross_paise(comp: Compensation) -> int:
    """Compute monthly recurring fixed gross in paise from a Compensation row."""
    return max(
        0,
        sum(
            int(getattr(comp, field, 0) or 0)
            for field in (
                "basic_monthly_paise",
                "hra_monthly_paise",
                "special_allowance_monthly_paise",
            )
        ),
    )


def project_income_over_cycle_pairs(
    *,
    emp_comps: list[Compensation],
    current_month_gross_paise: int,
    current_recurring_monthly_paise: int,
    one_time_paise: int,
    all_pairs: list[tuple[int, int]],
    current_pair: tuple[int, int],
    prior_actual_gross_paise: int,
    has_prior_history: bool,
    joining_date: Optional[date],
    exit_date: Optional[date],
    previous_employer_income_paise: int = 0,
) -> int:
    """Estimate verified FY annual or TN/KL half-yearly income using actuals + scheduled revisions + join/exit bounds."""
    if not all_pairs:
        return max(0, int(current_month_gross_paise or 0))

    cur_idx = all_pairs.index(current_pair) if current_pair in all_pairs else 0
    elapsed_pairs = all_pairs[:cur_idx]
    future_pairs = all_pairs[cur_idx + 1 :]

    def _comp_for_month(mm: int, yy: int) -> int:
        month_start = date(yy, mm, 1)
        month_end = date(yy, mm, calendar.monthrange(yy, mm)[1])
        if joining_date and joining_date > month_end:
            return 0
        if exit_date and exit_date < month_start:
            return 0
        eligible = [c for c in emp_comps if getattr(c, "effective_date", None) and c.effective_date <= month_end]
        if not eligible:
            return current_recurring_monthly_paise
        latest = max(eligible, key=lambda c: c.effective_date)
        fixed = comp_monthly_fixed_gross_paise(latest)
        return fixed if fixed > 0 else current_recurring_monthly_paise

    prior_total = max(0, int(prior_actual_gross_paise or 0))
    if not has_prior_history and elapsed_pairs:
        # When no prior payslip/YTD records exist (e.g., onboarding mid-cycle), backfill
        # only elapsed months on or after joining_date using compensation effective history.
        prior_total = sum(_comp_for_month(mm, yy) for mm, yy in elapsed_pairs)

    future_total = 0
    cur_end = date(current_pair[1], current_pair[0], calendar.monthrange(current_pair[1], current_pair[0])[1])
    if not (exit_date and exit_date <= cur_end):
        future_total = sum(_comp_for_month(mm, yy) for mm, yy in future_pairs)

    return max(0, prior_total + int(current_month_gross_paise or 0) + future_total + max(0, int(previous_employer_income_paise or 0)))


async def load_branches_entities_and_rules(
    session: AsyncSession,
    *,
    company_id: Optional[uuid.UUID],
    employees: list[Any],
    period_start: date,
    period_end: Optional[date] = None,
    table_available_fn: Any,
) -> tuple[
    dict[uuid.UUID, Branch],
    dict[uuid.UUID, LegalEntity],
    dict[str, StateStatutoryRule],
    dict[uuid.UUID, EmployeeEntityTransfer],
]:
    """Bulk preload branches (including date-effective transfers), entities, and StateStatutoryRules."""
    branches_by_id: dict[uuid.UUID, Branch] = {}
    entities_by_id: dict[uuid.UUID, LegalEntity] = {}
    state_rules_by_code: dict[str, StateStatutoryRule] = {}
    transfers_by_emp: dict[uuid.UUID, EmployeeEntityTransfer] = {}

    if not employees:
        return branches_by_id, entities_by_id, state_rules_by_code, transfers_by_emp

    on_end = period_end or period_start
    emp_ids = [e.id for e in employees]
    if emp_ids and await table_available_fn(session, "employee_entity_transfers"):
        tr_stmt = select(EmployeeEntityTransfer).where(
            bulk_membership(session, EmployeeEntityTransfer.employee_id, emp_ids),
            EmployeeEntityTransfer.effective_date <= on_end,
        ).order_by(EmployeeEntityTransfer.effective_date.desc())
        if company_id is not None:
            tr_stmt = tr_stmt.where(EmployeeEntityTransfer.company_id == company_id)
        for tr in (await session.execute(tr_stmt)).scalars().all():
            if tr.employee_id not in transfers_by_emp:
                transfers_by_emp[tr.employee_id] = tr

    branch_ids = list(
        {e.branch_id for e in employees if getattr(e, "branch_id", None)}
        | {t.to_branch_id for t in transfers_by_emp.values() if getattr(t, "to_branch_id", None)}
    )
    if branch_ids and await table_available_fn(session, "branches"):
        for br in (await session.execute(select(Branch).where(bulk_membership(session, Branch.id, branch_ids)))).scalars().all():
            branches_by_id[br.id] = br

    entity_ids = list(
        {e.legal_entity_id for e in employees if getattr(e, "legal_entity_id", None)}
        | {t.to_legal_entity_id for t in transfers_by_emp.values() if getattr(t, "to_legal_entity_id", None)}
    )
    if entity_ids and await table_available_fn(session, "legal_entities"):
        for le in (await session.execute(select(LegalEntity).where(bulk_membership(session, LegalEntity.id, entity_ids)))).scalars().all():
            entities_by_id[le.id] = le

    if await table_available_fn(session, "state_statutory_rules"):
        rule_q = select(StateStatutoryRule).where(
            StateStatutoryRule.is_active == True,  # noqa: E712
            StateStatutoryRule.effective_from <= period_start,
            or_(StateStatutoryRule.effective_to.is_(None), StateStatutoryRule.effective_to >= period_start),
        )
        if company_id is not None:
            rule_q = rule_q.where(or_(StateStatutoryRule.company_id == company_id, StateStatutoryRule.company_id.is_(None)))
        else:
            rule_q = rule_q.where(StateStatutoryRule.company_id.is_(None))
        all_rules = list((await session.execute(rule_q)).scalars().all())
        all_rules.sort(key=lambda r: (bool(company_id and r.company_id == company_id), r.effective_from), reverse=True)
        for sr in all_rules:
            if sr.state_code not in state_rules_by_code:
                state_rules_by_code[sr.state_code] = sr

    return branches_by_id, entities_by_id, state_rules_by_code, transfers_by_emp


def resolve_state_and_branch_for_employee(
    *,
    emp: Any,
    branches_by_id: dict[uuid.UUID, Branch],
    entities_by_id: dict[uuid.UUID, LegalEntity],
    transfers_by_emp: dict[uuid.UUID, EmployeeEntityTransfer],
    config: Any,
) -> tuple[str, Optional[Branch]]:
    """Resolve work state and branch using effective transfers first, then current branch/entity/employee."""
    tr = transfers_by_emp.get(emp.id)
    eff_branch_id = (tr.to_branch_id if tr and tr.to_branch_id else None) or getattr(emp, "branch_id", None)
    eff_entity_id = (tr.to_legal_entity_id if tr and tr.to_legal_entity_id else None) or getattr(emp, "legal_entity_id", None)
    br = branches_by_id.get(eff_branch_id) if eff_branch_id else None
    le = entities_by_id.get(eff_entity_id) if eff_entity_id else None
    if br is not None and br.company_id == emp.company_id and br.state_code:
        return StatutoryService._state_code(br.state_code), br
    if le is not None and le.company_id == emp.company_id and le.state_code:
        return StatutoryService._state_code(le.state_code), br
    legacy_state = (
        getattr(emp, "state_code", None)
        or getattr(emp, "state", None)
        or getattr(emp, "branch", None)
        or getattr(emp, "work_location", None)
        or getattr(config, "pt_state", None)
        or "MAHARASHTRA"
    )
    return StatutoryService._state_code(legacy_state), br


def evaluate_pt_and_lwf_with_context(
    *,
    emp: Any,
    branch: Optional[Branch],
    emp_state: str,
    state_rule: Optional[StateStatutoryRule],
    gross_paise: int,
    period_month: int,
    period_start: date,
    annual_salary_paise: Optional[int],
    half_yearly_income_paise: Optional[int],
    ytd_pt_paise: Optional[int],
    half_year_pt_paid_paise: int,
    is_exit_month: bool,
    regime: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Call StatutoryService.calculate_pt and calculate_lwf with complete resolved context."""
    municipality = (
        getattr(branch, "municipality_code", None)
        or getattr(branch, "city", None)
        or getattr(emp, "municipality_code", None)
        or getattr(emp, "work_location", None)
    )
    prev_emp_pt = int(getattr(emp, "previous_employer_pt_paise", 0) or 0)
    pt_res = StatutoryService.calculate_pt(
        gross_monthly_paise=gross_paise,
        state=emp_state,
        month=period_month,
        gender=getattr(emp, "gender", None),
        rule=state_rule,
        effective_date=period_start,
        municipality=municipality,
        annual_salary_paise=annual_salary_paise,
        half_yearly_income_paise=half_yearly_income_paise,
        ytd_pt_paise=ytd_pt_paise,
        previous_employer_pt_paise=prev_emp_pt,
        half_year_pt_paid_paise=half_year_pt_paid_paise,
        age=None,
        date_of_birth=getattr(emp, "date_of_birth", None),
        is_pwd=bool(getattr(emp, "is_pwd", False)),
        disability_percent=getattr(emp, "disability_percent", None),
        pwd_certificate_ref=getattr(emp, "pwd_certificate_ref", None),
        pwd_exemption_status=getattr(emp, "pwd_exemption_status", None),
        pwd_exemption_valid_from=getattr(emp, "pwd_exemption_valid_from", None),
        pwd_exemption_valid_to=getattr(emp, "pwd_exemption_valid_to", None),
        require_verified_pwd=True,
        is_armed_forces_exempt=bool(getattr(emp, "is_armed_forces_exempt", False)),
        is_exit_month=is_exit_month,
        regime=regime,
    )
    lwf_res = StatutoryService.calculate_lwf(
        gross_monthly_paise=gross_paise,
        state=emp_state,
        month=period_month,
        rule=state_rule,
        effective_date=period_start,
        establishment_type=getattr(branch, "establishment_type", None) or getattr(emp, "establishment_type", None),
        establishment_employee_count=getattr(branch, "establishment_employee_count", None),
        sub_territory=getattr(branch, "sub_territory", None),
        employee_category=getattr(emp, "employee_lwf_category", None),
        is_apprentice=bool(getattr(emp, "is_apprentice", False)),
        is_part_time=bool(getattr(emp, "is_part_time", False)),
    )
    return pt_res, lwf_res


async def load_half_year_totals_by_employee(
    session: AsyncSession,
    *,
    company_id: Optional[uuid.UUID],
    employee_ids: list[uuid.UUID],
    period_month: int,
    period_year: int,
    fy_label: str,
    table_available_fn: Any,
) -> dict[uuid.UUID, tuple[int, int, int]]:
    """Return {employee_id: (prior_hy_gross_paise, prior_hy_pt_paise, count)} before current month."""
    result: dict[uuid.UUID, tuple[int, int, int]] = {}
    if not employee_ids:
        return result
    _, elapsed_hy, _ = half_year_pairs_for_period(period_month, period_year)
    if not elapsed_hy:
        return result

    slip_stmt = (
        select(
            Payslip.employee_id,
            func.coalesce(func.sum(Payslip.gross_earnings), 0),
            func.coalesce(func.sum(Payslip.professional_tax), 0),
            func.count(Payslip.id),
        )
        .where(
            bulk_membership(session, Payslip.employee_id, employee_ids),
            Payslip.company_id == company_id,
            or_(*[and_(Payslip.period_month == mm, Payslip.period_year == yy) for mm, yy in elapsed_hy]),
        )
        .group_by(Payslip.employee_id)
    )
    for eid, gr, pt_amt, cnt in (await session.execute(slip_stmt)).all():
        result[eid] = (int(as_decimal(gr) * 100), int(as_decimal(pt_amt) * 100), int(cnt or 0))

    if await table_available_fn(session, "employee_ytd_salaries"):
        payslip_exists = select(Payslip.id).where(
            Payslip.employee_id == EmployeeYTDSalary.employee_id,
            Payslip.period_month == EmployeeYTDSalary.period_month,
            Payslip.period_year == EmployeeYTDSalary.period_year,
        ).exists()
        ytd_stmt = (
            select(
                EmployeeYTDSalary.employee_id,
                func.coalesce(func.sum(EmployeeYTDSalary.gross_earnings_paise), 0),
                func.coalesce(func.sum(EmployeeYTDSalary.pt_paise), 0),
                func.count(EmployeeYTDSalary.id),
            )
            .where(
                bulk_membership(session, EmployeeYTDSalary.employee_id, employee_ids),
                EmployeeYTDSalary.financial_year == fy_label,
                or_(*[and_(EmployeeYTDSalary.period_month == mm, EmployeeYTDSalary.period_year == yy) for mm, yy in elapsed_hy]),
                ~payslip_exists,
            )
            .group_by(EmployeeYTDSalary.employee_id)
        )
        if company_id is not None:
            ytd_stmt = ytd_stmt.where(EmployeeYTDSalary.company_id == company_id)
        for eid, gr, pt_amt, cnt in (await session.execute(ytd_stmt)).all():
            prev = result.get(eid, (0, 0, 0))
            result[eid] = (prev[0] + int(gr or 0), prev[1] + int(pt_amt or 0), prev[2] + int(cnt or 0))

    return result
