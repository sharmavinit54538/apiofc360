"""Deterministic payroll reporting. No prompt, LLM or synthetic data path."""
import asyncio
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException
from pydantic import ValidationError
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis_client import redis_client
from app.repositories.ai_payroll_repository import AIPayrollRepository, month_after, SETTLED, ZERO
from app.schemas import ai_payroll as schema
from app.schemas.ai_hub.payroll_insights import PayrollAnalysisResult, TaxAuditResult

logger = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))


def today():
    return datetime.now(IST).date()


def label(month):
    return month.isoformat()[:7]


def change(current, previous):
    return (current - previous) * 100 / previous if previous else None


def forecast(row):
    if row and row.active == row.assigned:
        return row.annual / 12 + (row.bonus or ZERO)
    return None


def summarize(runs, rows, batches, *, filtered=False):
    """Use posted slips first, run totals only before slips exist."""
    departments = defaultdict(lambda: dict(net=ZERO, headcount=0, bonus=ZERO, overtime=ZERO))
    totals = dict(net=ZERO, gross=ZERO, deductions=ZERO, bonus=ZERO, lop=ZERO, overtime=ZERO)
    paid = headcount = 0
    pending = ZERO
    represented = set()
    for row in rows:
        represented.add(row.run_id)
        dept = departments[row.department]
        dept["headcount"] += row.headcount
        headcount += row.headcount
        paid += row.paid
        pending += row.pending
        for key in totals:
            value = row.ot_paise / Decimal(100) if key == "overtime" else getattr(row, key)
            totals[key] += value
            if key in dept:
                dept[key] += value
    if not filtered:
        for run in runs:
            if run.id not in represented and not run.has_slips:
                totals["net"] += run.total_net
                if run.id in batches:
                    pending += batches[run.id].pending_paise / Decimal(100)
    return totals, departments, pending, paid, headcount


def processing_status(runs, pending, paid, headcount, batches):
    if not runs:
        return "NOT_STARTED"
    states = {r.status for r in runs}
    if pending or any(b.open for b in batches.values()):
        return "PARTIALLY_PAID" if paid or "PARTIALLY_PAID" in states else "PENDING_DISBURSEMENT"
    if states <= set(SETTLED) or (paid and paid == headcount):
        return "COMPLETED"
    if len(states) > 1:
        return "PROCESSING"
    state = states.pop()
    if state in ("DRAFT", "APPROVED", "LOCKED", "PARTIALLY_PAID", "FAILED"):
        return state
    if state == "PAYMENT_PENDING":
        return "PENDING_DISBURSEMENT"
    return "LOCKED" if state == "FINALIZED" or all(r.is_locked for r in runs) else "PROCESSING"


def variance(current, prior, departments, old_departments):
    results = []
    for name in ("net", "bonus", "overtime", "lop", "deductions"):
        delta = current[name] - prior[name]
        if delta:
            results.append(schema.Insight(code=f"{name.upper()}_CHANGE", change=delta))
    for department, values in departments.items():
        delta = values["net"] - old_departments.get(department, {}).get("net", ZERO)
        if delta > 0:
            results.append(schema.Insight(code="DEPARTMENT_INCREASE", department=department, change=delta))
    return results


class AIPayrollService:
    def __init__(self, session: AsyncSession, company_id: UUID):
        self.repo = AIPayrollRepository(session, company_id)

    async def resolve(self, period=None):
        current = today().replace(day=1)
        if period:
            return period, False
        resolved = await self.repo.latest(current) or current
        return resolved, resolved != current

    async def get_dashboard(self, period=None, refresh=False) -> schema.PayrollSnapshot:
        resolved, fallback = await self.resolve(period)
        key = f"ai_payroll:dashboard:{self.repo.company}:{label(resolved)}"
        if not refresh:
            try:
                raw = await asyncio.wait_for(redis_client.get(key), timeout=0.1)
                if raw:
                    cached = schema.PayrollSnapshot.model_validate_json(raw)
                    cached.meta.fallback_to_latest_period = fallback
                    return cached
            except (RedisError, OSError, RuntimeError, ValidationError):
                logger.warning("Payroll dashboard cache miss due to Redis or invalid payload")
        result = await self._dashboard(resolved, fallback)
        try:
            await asyncio.wait_for(redis_client.set(key, result.model_dump_json(), ttl_seconds=180), timeout=0.1)
        except (RedisError, OSError, RuntimeError, ValidationError):
            logger.warning("Payroll dashboard cache write unavailable")
        return result

    async def comparison(self, period, department=None, run_id=None):
        runs, previous = await self.repo.cycles(period, run_id)
        if not runs:
            previous = []
        if len({r.currency for r in runs + previous}) > 1:
            raise HTTPException(409, "Payroll cycles use different currencies. A consolidated total is unavailable.")
        rows = await self.repo.costs(runs + previous, department)
        ids = {r.id for r in runs}
        batches = await self.repo.batches(list(ids))
        current = summarize(runs, [r for r in rows if r.run_id in ids], batches, filtered=bool(department))
        prior = summarize(previous, [r for r in rows if r.run_id not in ids], {}, filtered=bool(department))
        return runs, previous, current, prior, batches

    async def _dashboard(self, period, fallback):
        runs, previous, current, prior, batches = await self.comparison(period)
        totals, departments, pending, paid, headcount = current
        old, old_departments = prior[:2]
        ids = [r.id for r in runs]
        currency = runs[0].currency if runs else "INR"
        salaries = await self.repo.readiness(period, currency)
        row = salaries.get(month_after(period))
        unlocked, issues = await self.repo.blockers(period, ids)
        filings = await self.repo.filings(period)
        insights = variance(totals, old, departments, old_departments) if previous else []
        overdue = 0
        now = today()
        for f in filings:
            if f.filed_at or f.status in ("FILED", "FILED_ON_TIME", "FILED_LATE", "PAID", "COMPLETED"):
                continue
            late = f.due_date < now or f.is_overdue or f.status == "OVERDUE"
            overdue += int(late)
            insights.append(schema.Insight(code="FILING_OVERDUE" if late else "FILING_DUE",
                                           due_date=f.due_date, title=f.title))
        active = row.active if row else 0
        missing = {
            "MISSING_SALARY": active - row.assigned if row else 0,
            "MISSING_BANK": row.bank_missing if row else 0,
            "MISSING_PAN": row.pan_missing if row else 0,
            "MISSING_UAN": row.uan_missing if row else 0,
            "PENDING_LEAVE": row.leave_pending if row else 0,
            "ATTENDANCE_UNLOCKED": unlocked,
            "OPEN_EXCEPTIONS": issues,
        }
        factors = []
        def factor(code, passed, total):
            if total:
                factors.append(schema.HealthFactor(code=code, passed=passed, total=total))

        if row:
            factor("SALARY", row.assigned, active)
            factor("BANK", active - row.bank_missing, active)
            factor("PAN", active - row.pan_missing, active)
            factor("UAN", row.eligible - row.uan_missing, row.eligible)
        factor("DISBURSEMENT", paid, headcount)
        batch_total = sum(b.total for b in batches.values())
        factor("BATCHES", batch_total - sum(b.open for b in batches.values()), batch_total)
        factor("FILINGS", len(filings) - overdue, len(filings))
        if runs:
            factor("NO_OPEN_EXCEPTIONS", int(not issues), 1)
        # Equal weight per measurable signal. No score when nothing was assessed.
        score = (sum(Decimal(f.passed) / f.total for f in factors) * 100 / len(factors)
                 if factors else None)
        data = schema.PayrollDashboardResponse(
            monthly_payroll=totals["net"], previous_month_payroll=old["net"],
            forecast_next_month=forecast(row), payroll_growth_pct=change(totals["net"], old["net"]),
            payroll_health_score=score, total_employees_paid=paid, pending_payroll=pending,
            payroll_processing_status=processing_status(runs, pending, paid, headcount, batches),
            readiness_checks=[schema.ReadinessCheck(code=k, count=v) for k, v in missing.items()],
            health_breakdown=factors, insights=insights, active_employees=active,
            overtime_cost=totals["overtime"], total_anomalies=issues,
            failed_payroll_count=sum(b.failed for b in batches.values()),
            compliance_score=Decimal(len(filings) - overdue) * 100 / len(filings) if filings else None,
        )
        states = {r.status for r in runs}
        reason = None
        if not runs:
            reason = "NO_RUN_FOR_PERIOD" if await self.repo.latest(period) else "NO_PAYROLL_RUNS"
        meta = schema.PayrollMeta(
            period=label(period), currency=currency, has_payroll_data=bool(runs), reason=reason,
            previous_period=label(date(previous[0].period_year, previous[0].period_month, 1)) if previous else None,
            source_run_id=ids[0] if len(ids) == 1 else None, source_run_ids=ids,
            source_run_status=next(iter(states)) if len(states) == 1 else ("MIXED" if states else None),
            fallback_to_latest_period=fallback, last_synced_at=datetime.now(timezone.utc),
        )
        return schema.PayrollSnapshot(data=data, meta=meta)

    async def get_forecast(self, months_ahead, department_id=None):
        period, _ = await self.resolve()
        runs, _, current, _, _ = await self.comparison(period)
        currency = runs[0].currency if runs else "INR"
        rows = await self.repo.readiness(period, currency, months_ahead, department_id)
        points = [schema.ForecastDataPoint(label=label(m), forecast_payroll=forecast(rows.get(m)))
                  for m in (month_after(period, i) for i in range(1, months_ahead + 1))]
        return schema.PayrollForecastResponse(
            period=f"Next {months_ahead} Months", data=points,
            actual_payroll=None if department_id else current[0]["net"],
            forecast_payroll=points[0].forecast_payroll,
        )

    async def get_cost_analysis(self, run_id=None, period=None, department=None):
        if run_id:
            period = await self.repo.run_period(run_id)
            if not period:
                raise HTTPException(404, "Payroll run not found.")
        period, _ = await self.resolve(period)
        runs, previous, current, prior, _ = await self.comparison(period, department, run_id)
        trend = []
        drivers = []
        if previous:
            prev = date(previous[0].period_year, previous[0].period_month, 1)
            trend.append({"month": label(prev), "cost": prior[0]["net"]})
            drivers = [i.code for i in variance(current[0], prior[0], current[1], prior[1])]
        if runs:
            trend.append({"month": label(period), "cost": current[0]["net"]})
        return schema.CostAnalysisResponse(
            total_payroll_cost=current[0]["net"], cost_trend=trend, cost_drivers=drivers,
            payroll_breakdown=current[0] if runs else {},
        )

    async def analyze(self, payload):
        period = date.fromisoformat(payload.cycle + "-01")
        cost = await self.get_cost_analysis(period=period, department=payload.department)
        pct = (change(cost.total_payroll_cost, cost.cost_trend[0].cost)
               if len(cost.cost_trend) == 2 else None)
        return PayrollAnalysisResult(
            cycle=payload.cycle, department=payload.department, totalPayrollCost=cost.total_payroll_cost,
            variancePercentage=pct, flaggedComponentsCount=int(pct is not None and abs(pct) > payload.thresholdPercentage),
            costDrivers=cost.cost_drivers, breakdown=cost.payroll_breakdown,
        )

    async def get_cost_by_department(self):
        period, _ = await self.resolve()
        _, _, current, _, _ = await self.comparison(period)
        items = [schema.DepartmentCostItem(
            department=name, total_cost=d["net"], headcount=d["headcount"],
            avg_salary=d["net"] / d["headcount"], bonus_cost=d["bonus"], overtime_cost=d["overtime"],
        ) for name, d in current[1].items()]
        return schema.CostByDepartmentResponse(total_payroll_cost=current[0]["net"], department_costs=items)

    async def get_benchmarking(self):
        rows = await self.repo.benchmarks(today())
        items = [schema.SalaryBenchmarkItem(**r, salary_gap=r["current_salary"] - r["company_avg"],
                                            recommendation="Compare with internal designation average.")
                 for r in rows]
        return schema.SalaryBenchmarkingResponse(total_employees_analyzed=len(items), items=items)

    async def get_anomalies(self, department_id=None):
        period, _ = await self.resolve()
        runs, _ = await self.repo.cycles(period)
        rows = await self.repo.anomalies([r.id for r in runs], department_id)
        items = [schema.AnomalyItem(**r, recommendation="Review the open payroll validation exception.")
                 for r in rows]
        return schema.PayrollAnomaliesResponse(total_anomalies=len(items), anomalies=items)

    async def get_fraud_detection(self, department_id=None):
        rows = await self.repo.duplicate_pans(department_id)
        flags = [schema.FraudFlagItem(**r, fraud_type="DUPLICATE_PAN", risk_level="HIGH",
                    description="Multiple active employees share a PAN.",
                    recommendation="Verify the employee records before payment.") for r in rows]
        return schema.FraudDetectionResponse(total_fraud_flags=len(flags), fraud_flags=flags)

    async def get_health_score(self):
        data = (await self.get_dashboard()).data
        return schema.PayrollHealthScoreResponse(
            health_score=data.payroll_health_score, compliance_score=data.compliance_score,
            failed_payroll_count=data.failed_payroll_count, insights=[i.code for i in data.insights],
        )

    async def get_analytics(self):
        cost = await self.get_cost_analysis()
        departments = await self.get_cost_by_department()
        return schema.PayrollAnalyticsResponse(
            monthly_trend=[{"month": r.month, "payroll_cost": schema.number(r.cost)} for r in cost.cost_trend],
            department_breakdown=[r.model_dump(mode="json") for r in departments.department_costs],
            cost_distribution=[{"category": r.department,
                                "percentage": schema.number(r.total_cost * 100 / departments.total_payroll_cost)}
                               for r in departments.department_costs if departments.total_payroll_cost],
        )

    async def get_employee_payroll_detail(self, employee_id):
        row = await self.repo.employee(employee_id, today())
        if not row:
            raise HTTPException(404, "Employee not found.")
        return schema.EmployeePayrollDetailResponse(**row)

    async def audit_taxes(self, payload):
        quarter = int(payload.quarter[-1]) if payload.quarter else None
        amount, negatives = await self.repo.tax(payload.taxYear, quarter)
        return TaxAuditResult(
            taxYear=payload.taxYear, quarter=payload.quarter, jurisdiction=payload.jurisdiction or "IN",
            totalTaxDeducted=amount or ZERO, discrepanciesCount=negatives,
            discrepancies=[{"issue": "NEGATIVE_TDS", "count": negatives}] if negatives else [],
        )
