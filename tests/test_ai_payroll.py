"""PostgreSQL API integration tests. Set AI_PAYROLL_TEST_DATABASE_URL to a migrated test DB."""
import json
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from time import perf_counter
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api import sidebar
from app.api.v1 import ai_payroll
from app.api.v1.ai_hub import agents, payroll_insights
from app.core.redis_client import redis_client
from app.db.base import tenant_id_ctx
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.company import Company
from app.models.employee import Employee
from app.models.payroll import PayrollAuditLog, PayrollRun, Payslip, SalaryStructure
from app.models.payroll_models import Compensation, PaymentBatch
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.utils.jwt import create_access_token

DASH = "/api/v1/ai/payroll/dashboard"
HUB = "/api/v1/ai-hub/payroll-insights"
DB_URL = os.getenv("AI_PAYROLL_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="Requires migrated AI_PAYROLL_TEST_DATABASE_URL")


@pytest.fixture
async def api(monkeypatch):
    assert "prod" not in DB_URL.split("/")[-1]
    engine = create_async_engine(DB_URL)
    token = tenant_id_ctx.set(None)
    monkeypatch.setattr("app.services.ai_payroll_service.today", lambda: date(2026, 12, 21))
    async with engine.connect() as conn, conn.begin() as tx:
        async with AsyncSession(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False) as db:
            a, b, actor = uuid4(), uuid4(), uuid4()
            db.add_all([Company(id=i, name=f"Test-{i}") for i in (a, b)])
            await db.flush()
            db.add(User(id=actor, company_id=a, name="Test", email=f"{actor}@example.org",
                        phone=str(actor.int)[:10], password_hash="x", role="hr_admin",
                        is_active=True, is_verified=True, account_status="ACTIVE"))
            await db.flush()
            claims = dict(company_id=str(a), role="hr_admin", sub=str(actor))
            app = FastAPI()
            for module in (ai_payroll, payroll_insights, agents, sidebar):
                app.include_router(module.router, prefix="/api/v1")
            app.dependency_overrides[get_current_user_claims] = lambda: claims
            app.dependency_overrides[get_db_session] = lambda: db
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                yield client, db, claims, a, b, app
        await tx.rollback()
    tenant_id_ctx.reset(token)
    await engine.dispose()


def employee(company):
    uid = uuid4()
    return Employee(id=uid, company_id=company, employee_id=uid.hex[:12], first_name="Test",
                    last_name="Person", personal_email=f"{uid}@example.org", phone=str(uid.int)[:10],
                    department="Sales", designation="Analyst", joining_date=date(2025, 1, 1), status="ACTIVE")


def run(company, month, status="PAID", amount=0):
    return PayrollRun(id=uuid4(), company_id=company, period_year=2026, period_month=month,
                      status=status, total_net=amount)


def slip(r, emp, amount, status="PAID"):
    return Payslip(company_id=r.company_id, employee_id=emp.id, payroll_run_id=r.id,
                   payslip_number=uuid4().hex[:24], period_year=r.period_year, period_month=r.period_month,
                   total_days_in_month=30, paid_days=30, gross_earnings=Decimal(amount),
                   net_pay=Decimal(amount), payment_status=status)


async def seed(db, a, b):
    one, two, other = employee(a), employee(a), employee(b)
    prior, current, foreign = run(a, 10), run(a, 11), run(b, 12)
    db.add_all([one, two, other, prior, current, foreign, run(a, 12, "VOID", 99999)])
    await db.flush()
    db.add_all([slip(prior, one, "1000.01"), slip(current, one, "1100.12"),
                slip(current, two, "200.34", "FAILED"), slip(foreign, other, "99999.99"),
                SalaryStructure(company_id=a, employee_id=one.id, annual_ctc=12000,
                                basic_monthly=1000, effective_from=date(2025, 1, 1)),
                SalaryStructure(company_id=a, employee_id=two.id, annual_ctc=24000,
                                basic_monthly=2000, effective_from=date(2025, 1, 1)),
                Compensation(company_id=a, employee_id=two.id, ctc_annual_paise=3600012,
                             effective_date=date(2026, 12, 1), status="SCHEDULED")])
    await db.flush()
    return current, other


async def test_empty_and_readiness(api):
    client, db, _, a, b, _ = api
    db.add_all([employee(a), employee(b), run(b, 12, amount=87)])
    await db.flush()
    response = await client.get(DASH)
    assert response.status_code == 200
    print("EMPTY", response.text)
    data, meta = response.json()["data"], response.json()["meta"]
    assert not meta["has_payroll_data"] and meta["reason"] == "NO_PAYROLL_RUNS"
    assert data["monthly_payroll"] == data["total_employees_paid"] == data["pending_payroll"] == 0
    assert data["forecast_next_month"] is None and data["payroll_growth_pct"] is None
    assert data["payroll_processing_status"] == "NOT_STARTED"
    checks = {x["code"]: x["count"] for x in data["readiness_checks"]}
    assert checks["MISSING_BANK"] == checks["MISSING_SALARY"] == 1
    assert not any(v in json.dumps(data) for v in ("1250000", "1200000", "1293750", "94.5"))


@pytest.mark.parametrize("failure", [TimeoutError, ConnectionError])
async def test_two_cycles_isolation_cache_and_llm(api, monkeypatch, failure):
    client, db, _, a, b, _ = api
    current, other = await seed(db, a, b)
    llm = Mock(side_effect=failure)
    monkeypatch.setattr("app.llm.client.get_llm_client", llm)
    response = await client.get(DASH)
    assert response.status_code == 200
    print("POPULATED", response.text)
    payload = json.loads(response.text, parse_float=Decimal)
    data, meta = payload["data"], payload["meta"]
    assert data["monthly_payroll"] == Decimal("1300.46")
    assert data["previous_month_payroll"] == Decimal("1000.01")
    assert data["payroll_growth_pct"] == Decimal("30.04")
    assert data["forecast_next_month"] == Decimal("4000.01")
    assert data["total_employees_paid"] == 1
    assert data["pending_payroll"] == Decimal("200.34")
    assert data["payroll_processing_status"] == "PARTIALLY_PAID"
    assert meta["period"] == "2026-11" and meta["fallback_to_latest_period"]
    assert meta["source_run_id"] == str(current.id) and not meta["is_ai_narrative_enabled"]
    llm.assert_not_called()
    assert await redis_client.get(f"ai_payroll:dashboard:{a}:2026-11")
    hub = (await client.get(HUB + "?year=2026&month=11")).json()
    assert hub["data"]["monthlyPayrollCost"] == hub["data"]["monthly_payroll"] == 1300.46
    assert not hub["meta"]["fallback_to_latest_period"]
    assert hub["meta"]["last_synced_at"] == meta["last_synced_at"]
    assert await db.scalar(select(func.count()).select_from(PayrollAuditLog).where(
        PayrollAuditLog.company_id == a, PayrollAuditLog.entity_type == "PayrollInsights")) == 2
    assert (await client.get(f"/api/v1/ai/payroll/employee/{other.id}")).status_code == 404
    assert (await client.get(DASH + f"?company_id={b}")).status_code == 403
    failed = await db.scalar(select(Payslip).where(Payslip.company_id == a, Payslip.payment_status == "FAILED"))
    failed.payment_status = "PAID"
    await db.flush()
    assert (await client.get(DASH)).json()["data"]["pending_payroll"] == 200.34
    fresh = (await client.get(DASH + "?refresh=true")).json()
    assert fresh["data"]["pending_payroll"] == 0
    assert fresh["data"]["payroll_processing_status"] == "COMPLETED"


async def test_batch_only_and_period_selection(api):
    client, db, _, a, _, _ = api
    r = run(a, 1, amount=800)
    db.add(r)
    await db.flush()
    db.add(PaymentBatch(company_id=a, run_id=r.id, batch_number=uuid4().hex,
                        source_account_id="test", status="FAILED", total_amount_paise=80000))
    await db.flush()
    result = (await client.get(DASH + "?period=2026-01")).json()
    assert result["data"]["pending_payroll"] == 800
    assert result["data"]["payroll_processing_status"] != "COMPLETED"
    assert (await client.get(DASH + "?period=2026-02")).json()["meta"]["reason"] == "NO_RUN_FOR_PERIOD"
    for query in ("month=3", "period=2026-13", "year=2025&month=1&period=2026-02"):
        assert (await client.get(DASH + "?" + query)).status_code == 422


@pytest.mark.parametrize("role", ["employee", "manager", "super_admin", "it_admin", "hr_admin"])
async def test_guard(api, role):
    client, _, claims, _, _, _ = api
    claims["role"] = role
    if role == "super_admin":
        claims.pop("company_id")
    if role == "hr_admin":
        claims["permissions"] = []
    for path in (DASH, HUB, HUB + "/dashboard", "/api/v1/ai-hub/agents/payroll-agent/history"):
        assert (await client.get(path)).status_code == 403


async def test_secondary_routes(api):
    client, db, _, a, b, _ = api
    await seed(db, a, b)
    for suffix in ("forecast", "cost-analysis", "cost-by-department", "benchmarking", "anomalies",
                   "fraud-detection", "health-score", "analytics"):
        assert (await client.get("/api/v1/ai/payroll/" + suffix)).status_code == 200
    assert (await client.get(HUB + "/anomalies")).status_code == 200
    assert (await client.post(HUB + "/tax-audit", json={"taxYear": 2026})).status_code == 200
    assert (await client.post(HUB + "/analyze", json={"cycle": "2026-11"})).status_code == 200


async def test_sidebar_live_family_check(api):
    client, db, claims, a, _, app = api
    del app.dependency_overrides[get_current_user_claims]
    actor, family = claims["sub"], uuid4()
    token = create_access_token(actor, "hr_admin", a, session_id=family)
    session = RefreshToken(user_id=actor, family_id=family, token_hash=uuid4().hex,
                           expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    db.add(session)
    await db.flush()
    client.headers["Authorization"] = f"Bearer {token}"
    timings = []
    for _ in range(11):
        start = perf_counter()
        assert (await client.get("/api/v1/sidebar/permissions?role=hr_admin")).status_code == 200
        timings.append(round(1000 * (perf_counter() - start), 2))
    print("WARM_MS", timings[1:])
    session.revoked = True
    await db.flush()
    assert (await client.get("/api/v1/sidebar/permissions?role=hr_admin")).status_code == 401


async def test_recurring_bonus_locks_exceptions_and_filing(api):
    from app.models.payroll import PayCycle, BonusPlan, BonusAward
    from app.models.payroll_models import PayrollPeriod, PayrollValidationException, VariableInput
    from app.models.payroll_compliance import ComplianceDueDate
    from app.models.leave import LeaveRequest

    client, db, _, a, b, _ = api
    current, _ = await seed(db, a, b)
    emp = await db.scalar(select(Employee).where(Employee.company_id == a))
    cycle = PayCycle(id=uuid4(), company_id=a, period_month=12, period_year=2026)
    plan = BonusPlan(id=uuid4(), company_id=a, name="Recurring", plan_type="RECURRING")
    period = PayrollPeriod(id=uuid4(), company_id=a, name="November", period_year=2026,
                           period_month=11, start_date=date(2026, 11, 1), end_date=date(2026, 11, 30),
                           pay_date=date(2026, 11, 30))
    db.add_all([cycle, plan, period])
    await db.flush()
    current.period_id = period.id
    db.add_all([
        BonusAward(company_id=a, employee_id=emp.id, pay_cycle_id=cycle.id, bonus_plan_id=plan.id,
                   amount=Decimal("111.11"), status="APPROVED"),
        BonusAward(company_id=a, employee_id=emp.id, pay_cycle_id=cycle.id, bonus_plan_id=plan.id,
                   amount=Decimal("88.12"), status="PENDING"),
        PayrollValidationException(company_id=a, run_id=current.id, employee_id=emp.id,
                                   code="MISSING_BANK", message="Test"),
        VariableInput(company_id=a, employee_id=emp.id, period_id=period.id, type="overtime",
                      description="Test", amount_paise=4567, status="APPROVED"),
        ComplianceDueDate(company_id=a, title="PF", period_month=11, period_year=2026,
                          period="2026-11", due_date=date(2026, 12, 4)),
        LeaveRequest(employee_id=emp.id, start_date=date(2026, 11, 3), end_date=date(2026, 11, 3),
                     leave_type="Sick", total_days=1, reason="Test"),
    ])
    await db.flush()
    data = (await client.get(DASH)).json()["data"]
    assert data["forecast_next_month"] == 4111.12
    assert data["overtime_cost"] == 45.67 and data["compliance_score"] == 0
    assert {"FILING_OVERDUE", "OVERTIME_CHANGE", "DEPARTMENT_INCREASE"} <= {i["code"] for i in data["insights"]}
    checks = {x["code"]: x["count"] for x in data["readiness_checks"]}
    assert checks["ATTENDANCE_UNLOCKED"] == checks["OPEN_EXCEPTIONS"] == checks["PENDING_LEAVE"] == 1
    assert (await client.get(HUB + "/anomalies")).json()["data"]["items"][0]["anomalyType"] == "MISSING_BANK"


async def test_agent_self_service_and_copilot(api):
    from app.agents.payroll_agent import PayrollAgent
    from app.api.payroll.routes.copilot import _generate_copilot_answer, _get_payroll_context

    client, db, _, a, b, _ = api
    empty = await _get_payroll_context(db, a)
    assert not _generate_copilot_answer("recent runs", empty)["metadata"]["tableData"]["rows"]
    _, other = await seed(db, a, b)
    assert not await PayrollAgent(db).get_latest_payslip(a, other.id)
    assert (await PayrollAgent(db).get_salary_history(b, other.id))[0]["net_pay"] == 99999.99
    context = await _get_payroll_context(db, a)
    assert "1,300.46" in _generate_copilot_answer("summary", context)["content"]
    result = await client.post("/api/v1/ai-hub/agents/payroll-agent/run", json={})
    assert result.json()["data"]["result"]["data"]["monthly_payroll"] == 1300.46


async def test_no_void_slip_revival_and_redis_unavailable(api, monkeypatch):
    from unittest.mock import AsyncMock
    client, db, _, a, _, _ = api
    r, emp = run(a, 12, amount=888), employee(a)
    db.add_all([r, emp])
    await db.flush()
    db.add(slip(r, emp, "888", "VOID"))
    await db.flush()
    monkeypatch.setattr(redis_client, "get", AsyncMock(side_effect=ConnectionError))
    monkeypatch.setattr(redis_client, "set", AsyncMock(side_effect=TimeoutError))
    result = (await client.get(DASH)).json()
    assert result["data"]["monthly_payroll"] == 0
    assert result["meta"]["period"] == "2026-12" and not result["meta"]["fallback_to_latest_period"]
