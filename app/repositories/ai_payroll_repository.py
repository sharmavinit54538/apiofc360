"""Tenant-bound reads from the same run, settlement and compensation tables as v2."""
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import Date, literal, and_, case, column, exists, func, or_, select, tuple_, values
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee as E
from app.models.employee_bank_account import EmployeeBankAccount as Bank
from app.models.leave import LeaveRequest as Leave
from app.models.payroll import (
    BonusAward, BonusPlan, PayCycle, PayrollRun as Run, Payslip as Slip, SalaryStructure as Salary,
)
from app.models.payroll_compliance import ComplianceDueDate as Filing
from app.models.payroll_models import (
    Compensation as Comp, PaymentBatch as Batch, PaymentBatchItem as Item,
    PayrollPeriod, PayrollValidationException as Issue, VariableInput,
)

VOID = ("VOID", "VOIDED", "CANCELLED", "CANCELED", "REVERSED", "DELETED", "REJECTED")
SETTLED = ("PAID", "COMPLETED")
PAID = ("PAID", "SUCCESS")
ZERO = Decimal(0)


def month_after(start: date, offset=1) -> date:
    year, month = divmod(start.month - 1 + offset, 12)
    return date(start.year + year, month + 1, 1)


def period_of(model):
    return tuple_(model.period_year, model.period_month)


def count_if(condition):
    return func.count().filter(condition)


class AIPayrollRepository:
    def __init__(self, session: AsyncSession, company_id: UUID):
        if not isinstance(company_id, UUID):
            raise ValueError("A company UUID is required")
        self.db = session
        self.company = company_id
        self.runs = and_(Run.company_id == company_id, Run.status.not_in(VOID))
        self.slips = and_(Slip.company_id == company_id, Slip.status.not_in(VOID),
                          Slip.payment_status.not_in(VOID))
        self.employees = and_(E.company_id == company_id, E.is_deleted.is_(False))
        self.active = and_(self.employees, E.is_active.is_(True),
                           E.status.not_in(("DISABLED", "INACTIVE", "DEACTIVATED", "ARCHIVED",
                                            "TERMINATED", "EXITED", "DELETED", "DRAFT")),
                           E.employment_status.not_in(("TERMINATED", "EXITED")))

    async def latest(self, current: date):
        stmt = (select(Run.period_year, Run.period_month).where(self.runs)
                .order_by((period_of(Run) == (current.year, current.month)).desc(),
                          Run.period_year.desc(), Run.period_month.desc()).limit(1))
        row = (await self.db.execute(stmt)).first()
        return date(*row, 1) if row else None

    async def cycles(self, period: date, run_id=None):
        # A company can run several legal entities in one month. Only compare
        # against a previous month when all its non-void runs are settled.
        target = (period.year, period.month)
        previous = (select(Run.period_year, Run.period_month)
                    .where(self.runs, period_of(Run) < target)
                    .group_by(Run.period_year, Run.period_month)
                    .having(func.bool_and(Run.status.in_(SETTLED)))
                    .order_by(Run.period_year.desc(), Run.period_month.desc()).limit(1))
        stmt = (select(Run.id, Run.period_year, Run.period_month, Run.status, Run.currency,
                       Run.total_net, Run.is_locked,
                       exists().where(Slip.payroll_run_id == Run.id,
                                      Slip.company_id == self.company).label("has_slips"))
                .where(self.runs, or_(period_of(Run) == target, period_of(Run).in_(previous)))
                .order_by(Run.id))
        rows = (await self.db.execute(stmt)).all()
        current = [r for r in rows if r[1:3] == target and (not run_id or r.id == run_id)]
        return current, [r for r in rows if r[1:3] != target]

    async def run_period(self, run_id):
        row = (await self.db.execute(select(Run.period_year, Run.period_month)
                                     .where(self.runs, Run.id == run_id))).first()
        return date(*row, 1) if row else None

    async def costs(self, runs, department=None):
        """One settlement per employee, even if payment was retried."""
        ids = [r.id for r in runs]
        if not ids:
            return []
        items = (select(Batch.run_id, Item.employee_id, Item.status,
                        func.row_number().over(
                            partition_by=(Batch.run_id, Item.employee_id),
                            order_by=(Batch.created_at.desc(), Item.created_at.desc(), Item.id.desc())
                        ).label("position"))
                 .join(Item, Item.batch_id == Batch.id)
                 .where(Batch.company_id == self.company, Item.company_id == self.company,
                        Batch.run_id.in_(ids), Batch.status.not_in(VOID), Item.status.not_in(VOID))
                 .subquery())
        ot = (select(VariableInput.period_id, VariableInput.employee_id,
                     func.sum(VariableInput.amount_paise).label("paise"))
              .where(VariableInput.company_id == self.company, VariableInput.status == "APPROVED",
                     VariableInput.type == "overtime",
                     VariableInput.period_id.in_(select(Run.period_id).where(self.runs, Run.id.in_(ids))))
              .group_by(VariableInput.period_id, VariableInput.employee_id).subquery())
        paid = or_(Slip.payment_status.in_(PAID), items.c.status.in_(PAID))
        unpaid = and_(Slip.payment_status.not_in(PAID),
                      or_(items.c.status.is_(None), items.c.status.not_in(PAID)), Slip.net_pay > 0)
        dept = func.coalesce(E.department, "Unassigned")
        stmt = (select(Run.id.label("run_id"), dept.label("department"),
                       func.sum(Slip.net_pay).label("net"), func.count().label("headcount"),
                       count_if(paid).label("paid"),
                       func.sum(case((unpaid, Slip.net_pay), else_=0)).label("pending"),
                       func.sum(Slip.bonus).label("bonus"), func.sum(Slip.lop_deduction).label("lop"),
                       func.sum(Slip.gross_earnings).label("gross"),
                       func.sum(Slip.total_deductions).label("deductions"),
                       func.coalesce(func.sum(ot.c.paise), 0).label("ot_paise"))
                .select_from(Slip).join(Run, Run.id == Slip.payroll_run_id)
                .outerjoin(E, and_(E.id == Slip.employee_id, self.employees))
                .outerjoin(items, and_(items.c.run_id == Run.id, items.c.employee_id == Slip.employee_id,
                                       items.c.position == 1))
                .outerjoin(ot, and_(ot.c.period_id == Run.period_id, ot.c.employee_id == Slip.employee_id))
                .where(self.slips, self.runs, Run.id.in_(ids))
                .group_by(Run.id, dept).order_by(dept, Run.id))
        if department:
            stmt = stmt.where(E.department == department)
        return (await self.db.execute(stmt)).all()

    async def batches(self, ids):
        if not ids:
            return {}
        # Retry batches replace failed items. Use initial batch totals only for
        # runs without slips, never add the same liability to payslip balances.
        outstanding = func.greatest(Batch.total_amount_paise - Batch.paid_amount_paise,
                                    Batch.failed_amount_paise, 0) + Batch.held_amount_paise
        stmt = (select(Batch.run_id, func.count().label("total"),
                       count_if(Batch.status.in_(("FAILED", "VALIDATION_FAILED"))).label("failed"),
                       count_if(Batch.status.not_in(("PAID", "RECONCILED", "COMPLETED"))).label("open"),
                       func.sum(case((and_(Batch.retry_of_batch_id.is_(None),
                                           Batch.status.not_in(("PAID", "COMPLETED"))), outstanding),
                                     else_=0)).label("pending_paise"))
                .where(Batch.company_id == self.company, Batch.run_id.in_(ids), Batch.status.not_in(VOID))
                .group_by(Batch.run_id))
        return {r.run_id: r for r in (await self.db.execute(stmt)).all()}

    def assignments(self, dates):
        # Match v2 precedence. Rank each source before aggregation, so overlapping
        # revisions cannot inflate headcount or forecast. Keep annual units intact.
        months = values(column("month", Date), name="months").data([(d,) for d in dates])
        def source(model, start, amount, valid, priority):
            return (select(months.c.month, model.employee_id, amount.label("annual"),
                           start.label("effective"), model.created_at, model.id,
                           priority.label("priority"), model.currency, model.fx_rate_to_inr)
                    .select_from(months).join(model, and_(start <= months.c.month,
                        or_(model.effective_to.is_(None), model.effective_to >= months.c.month)))
                    .where(model.company_id == self.company, valid))
        choices = source(Comp, Comp.effective_date, case(
            (Comp.ctc_annual_paise > 0, Comp.ctc_annual_paise),
            else_=(Comp.basic_monthly_paise + Comp.hra_monthly_paise +
                   Comp.special_allowance_monthly_paise) * 12) / Decimal(100),
                         Comp.status.in_(("ACTIVE", "SCHEDULED", "SUPERSEDED")), literal(0)).union_all(
            source(Salary, Salary.effective_from, case(
                (Salary.annual_ctc > 0, Salary.annual_ctc),
                else_=(Salary.basic_monthly + Salary.hra_monthly + Salary.conveyance_monthly +
                       Salary.special_allowance_monthly) * 12), Salary.is_active.is_(True), literal(1))
        ).subquery()
        c = choices.c
        return (select(c.month, c.employee_id, c.annual, c.currency, c.fx_rate_to_inr,
                       func.row_number().over(partition_by=(c.month, c.employee_id),
                           order_by=(c.priority, c.effective.desc(), c.created_at.desc(), c.id.desc())
                       ).label("position")).subquery())

    async def readiness(self, period, currency, horizon=1, department_id=None):
        dates = [month_after(period, n) for n in range(1, horizon + 1)]
        assignments = self.assignments(dates)
        a = assignments.c
        months = values(column("month", Date), name="targets").data([(d,) for d in dates])
        month = months.c.month
        bank = exists().where(Bank.employee_id == E.id, E.company_id == self.company,
                              func.length(Bank.account_number) > 0, func.length(Bank.ifsc_code) > 0)
        leave = exists().where(Leave.employee_id == E.id, E.company_id == self.company,
                               Leave.status == "PENDING", Leave.start_date < dates[0],
                               Leave.end_date >= period)
        bonus = (select(BonusAward.employee_id, PayCycle.period_year, PayCycle.period_month,
                        func.sum(BonusAward.amount).label("amount"))
                 .join(BonusPlan, BonusPlan.id == BonusAward.bonus_plan_id)
                 .join(PayCycle, PayCycle.id == BonusAward.pay_cycle_id)
                 .where(BonusAward.company_id == self.company, BonusPlan.company_id == self.company,
                        PayCycle.company_id == self.company, PayCycle.status.not_in(VOID),
                        BonusAward.status.in_(("APPROVED", "QUEUED")), BonusPlan.is_active.is_(True),
                        BonusPlan.plan_type == "RECURRING",
                        period_of(PayCycle).in_([(d.year, d.month) for d in dates]))
                 .group_by(BonusAward.employee_id, PayCycle.period_year, PayCycle.period_month).subquery())
        annual = case((a.currency == currency, a.annual),
                      (and_(currency == "INR", a.fx_rate_to_inr > 0), a.annual * a.fx_rate_to_inr))
        stmt = (select(month, func.count(E.id).label("active"),
                       count_if(annual > 0).label("assigned"),
                       func.sum(annual).label("annual"), func.sum(bonus.c.amount).label("bonus"),
                       count_if(~bank).label("bank_missing"), count_if(leave).label("leave_pending"),
                       count_if(func.coalesce(func.length(E.pan_number), 0) == 0).label("pan_missing"),
                       count_if(E.is_pf_eligible).label("eligible"),
                       count_if(and_(E.is_pf_eligible, func.coalesce(func.length(E.uan_number), 0) == 0))
                       .label("uan_missing"))
                .select_from(months).join(E, and_(self.active, E.joining_date <= month))
                .outerjoin(assignments, and_(a.employee_id == E.id, a.month == month, a.position == 1))
                .outerjoin(bonus, and_(bonus.c.employee_id == E.id,
                                       bonus.c.period_year == func.extract("year", month),
                                       bonus.c.period_month == func.extract("month", month)))
                .group_by(month))
        if department_id:
            stmt = stmt.where(E.department_id == department_id)
        return {r.month: r for r in (await self.db.execute(stmt)).all()}

    async def blockers(self, period, ids):
        target = (period.year, period.month)
        periods = (select(func.count()).where(PayrollPeriod.company_id == self.company,
                   period_of(PayrollPeriod) == target, PayrollPeriod.status.not_in(VOID),
                   PayrollPeriod.attendance_locked_at.is_(None)).scalar_subquery())
        issues = (select(func.count()).where(Issue.company_id == self.company, Issue.run_id.in_(ids),
                                              Issue.status == "OPEN").scalar_subquery())
        return (await self.db.execute(select(periods, issues))).one()

    async def filings(self, period):
        stmt = (select(Filing.title, Filing.due_date, Filing.status, Filing.filed_at, Filing.is_overdue)
                .where(Filing.company_id == self.company, Filing.status.not_in(VOID),
                       period_of(Filing) == (period.year, period.month))
                .order_by(Filing.due_date, Filing.title))
        return (await self.db.execute(stmt)).all()

    async def benchmarks(self, today):
        assignments = self.assignments([today])
        a = assignments.c
        monthly = a.annual * a.fx_rate_to_inr / 12
        stmt = (select(E.id.label("employee_id"), (E.first_name + " " + E.last_name).label("employee_name"),
                       E.department, E.designation.label("role"), monthly.label("current_salary"),
                       func.avg(monthly).over(partition_by=E.designation).label("company_avg"))
                .join(assignments, and_(a.employee_id == E.id, a.position == 1))
                .where(self.active, a.annual > 0, E.joining_date <= today).order_by(E.id))
        return (await self.db.execute(stmt)).mappings().all()

    async def anomalies(self, ids, department_id):
        stmt = (select(Issue.id, E.id.label("employee_id"),
                       (E.first_name + " " + E.last_name).label("employee_name"), E.department,
                       Issue.code.label("issue"), Issue.severity)
                .join(E, E.id == Issue.employee_id)
                .where(self.employees, Issue.company_id == self.company,
                       Issue.run_id.in_(ids), Issue.status == "OPEN").order_by(Issue.id))
        if department_id:
            stmt = stmt.where(E.department_id == department_id)
        return (await self.db.execute(stmt)).mappings().all()

    async def duplicate_pans(self, department_id):
        duplicates = (select(E.pan_number_blind_idx).where(self.active, E.pan_number_blind_idx.is_not(None))
                      .group_by(E.pan_number_blind_idx).having(func.count() > 1))
        stmt = (select(E.id.label("employee_id"), (E.first_name + " " + E.last_name).label("employee_name"),
                       E.department).where(self.active, E.pan_number_blind_idx.in_(duplicates)).order_by(E.id))
        if department_id:
            stmt = stmt.where(E.department_id == department_id)
        return (await self.db.execute(stmt)).mappings().all()

    async def employee(self, employee_id, today):
        assignments = self.assignments([today])
        a = assignments.c
        stmt = (select(E.id.label("employee_id"), (E.first_name + " " + E.last_name).label("employee_name"),
                       E.department, E.designation, a.annual.label("ctc"), Slip.gross_earnings.label("monthly_gross"),
                       Slip.net_pay.label("monthly_net"), func.count(Slip.id).over().label("payslip_count"))
                .select_from(E).outerjoin(assignments, and_(a.employee_id == E.id, a.position == 1))
                .outerjoin(Slip, and_(Slip.employee_id == E.id, self.slips,
                                      Slip.payroll_run_id.in_(select(Run.id).where(self.runs))))
                .where(self.employees, E.id == employee_id)
                .order_by(Slip.period_year.desc(), Slip.period_month.desc()).limit(1))
        return (await self.db.execute(stmt)).mappings().first()

    async def tax(self, year, quarter):
        # Indian FY starts in April. Pending payments have not been reconciled.
        start = month_after(date(year, 4, 1), 3 * (quarter - 1) if quarter else 0)
        end = month_after(start, 3 if quarter else 12)
        stmt = (select(func.sum(Slip.tds), count_if(Slip.tds < 0))
                .join(Run, Run.id == Slip.payroll_run_id)
                .where(self.slips, self.runs, Slip.payment_status == "PAID", Slip.currency == "INR",
                       period_of(Run) >= (start.year, start.month), period_of(Run) < (end.year, end.month)))
        return (await self.db.execute(stmt)).one()
